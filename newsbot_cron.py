"""Manage the single Newsbot job in the current user's external crontab."""
import hashlib
import os
import re
import shlex
import subprocess

FREQUENCY = ("Минимальный интервал между запусками составляет 1 час. "
             "Укажите конкретную минуту запуска в первом поле выражения cron.")
MESSAGES = {
    "absent": "Расписание Newsbot не настроено.",
    "missing": "Задание Newsbot не найдено.",
    "duplicates": "Обнаружены дублирующиеся задания Newsbot.",
    "ambiguous": "Не удалось однозначно определить задание Newsbot. Обратитесь к администратору сервера.",
    "syntax": "Недопустимый синтаксис cron.",
    "frequency": FREQUENCY,
    "read_failed": "Не удалось прочитать crontab.",
    "write_failed": "Не удалось сохранить расписание.",
    "unavailable": "Cron недоступен на сервере.",
    "stopped": "Служба cron не запущена.",
    "conflict": "Crontab изменился. Проверьте расписание и повторите сохранение.",
    "unsupported": "Windows/manual. Планировщик заданий настраивается на сервере.",
}
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DAYS = "sun mon tue wed thu fri sat".split()


class CronError(Exception):
    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


def field_number(text):
    digits = text.lstrip("0") or "0"
    # Every numeric field tops out at 59. Avoid converting unbounded input.
    return int(digits) if len(digits) <= 2 else 60


def expression(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9*/, \t-]+", value):
        raise CronError("syntax")
    fields = value.split()
    if len(fields) != 5:
        raise CronError("syntax")
    if not fields[0].isdigit() or field_number(fields[0]) > 59:
        raise CronError("frequency" if re.fullmatch(r"[0-9*/,\-]+", fields[0]) else "syntax")
    for field, low, high, names in zip(fields[1:], (0, 1, 1, 0), (23, 31, 12, 7),
                                       ([], [], MONTHS, DAYS)):
        if field.lower() in names:
            continue
        for part in field.split(","):
            match = re.fullmatch(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?", part)
            if not match:
                raise CronError("syntax")
            if match[2] and (not match[2].strip("0") or
                             (match[1] != "*" and "-" not in match[1])):
                raise CronError("syntax")
            if match[1] == "*":
                if "," in field:
                    raise CronError("syntax")
                continue
            ends = match[1].split("-")
            first, last = field_number(ends[0]), field_number(ends[-1])
            if not low <= first <= last <= high:
                raise CronError("syntax")
    return " ".join(fields)


def run_crontab(option, data=None):
    try:
        return subprocess.run(["crontab", option], input=data, capture_output=True,
                              timeout=4, env=os.environ | {"LC_ALL": "C"})
    except FileNotFoundError:
        raise CronError("unavailable") from None
    except (OSError, subprocess.SubprocessError):
        raise CronError("read_failed" if option == "-l" else "write_failed") from None


def read_table():
    proc = run_crontab("-l")
    if proc.returncode == 0 and not proc.stderr:
        return proc.stdout
    if (proc.returncode == 1 and not proc.stdout and
            re.fullmatch(rb"no crontab for [^\r\n]+\n?", proc.stderr)):
        return None
    raise CronError("read_failed")


def service_state():
    try:
        proc = subprocess.run(["systemctl", "show", "cron.service", "-p", "LoadState",
                               "-p", "ActiveState"], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = proc.stdout.splitlines()
    if proc.returncode == 0 and b"LoadState=loaded" in lines:
        if b"ActiveState=active" in lines:
            return "active"
        if b"ActiveState=inactive" in lines or b"ActiveState=failed" in lines:
            return "stopped"
    return "unknown"


class Table:
    def __init__(self, raw, root):
        self.raw = raw
        self.revision = hashlib.sha256(b"absent" if raw is None else b"table:" + raw).hexdigest()
        self.lines = (raw or b"").split(b"\n")
        self.jobs = []
        self.expression = None
        path = str(root / "cron-newsbot.sh")
        self.command = "/bin/sh " + shlex.quote(path)
        if any(c in path for c in "\r\n%") or (raw and (b"\0" in raw or not raw.endswith(b"\n"))):
            self.state = "read_failed"
            return
        # Accept only literal wrapper invocations, never evaluate shell text.
        literals = {shlex.quote(path), "'" + path + "'"} if "'" not in path else {shlex.quote(path)}
        if not any(c in path for c in '"$`\\'):
            literals.add('"' + path + '"')
        task = re.compile(r"(?:(?:/bin/)?sh[ \t]+)?(?:" + "|".join(map(re.escape, literals)) + ")")
        zone = ""
        env_jobs = set()
        project_vars = set()
        # These signals can block a write. Only the exact wrapper above authorizes replacement.
        project_path = re.compile(r"(?:^|[\s=;&|()<>])" + re.escape(str(root)) + r"(?=$|[/\s;&|()<>%])")
        targets = ("cron-newsbot.sh", str(root / "prelaunch.py"), str(root / "main.py"))
        for index, line in enumerate(self.lines):
            text = line.decode(errors="replace").strip(" \t")
            if not text or text.startswith("#"):
                continue
            literal_text = re.sub(r"""['"\\]""", "", text)
            refs = re.findall(r"\$\{?([A-Za-z_]\w*)", text)
            in_project = (project_path.search(literal_text) or "HOME" in project_vars
                          or not project_vars.isdisjoint(refs))
            relative_launcher = in_project and any(
                not token.startswith("/") and token.rsplit("/", 1)[-1] in {"prelaunch.py", "main.py"}
                for token in re.split(r"[\s=;&|()<>%]+", literal_text)
            )
            possible_job = (any(target in literal_text or target in text for target in targets)
                            or relative_launcher
                            or not env_jobs.isdisjoint(refs))
            env = re.fullmatch(r"([A-Za-z_]\w*)[ \t]*=[ \t]*(.*)", text)
            if env:
                name, value = env[1], env[2].strip().strip("\"'")
                if name == "CRON_TZ":
                    zone = value
                if value.rstrip("/") == str(root):
                    project_vars.add(name)
                else:
                    project_vars.discard(name)
                if possible_job:
                    env_jobs.add(name)
                else:
                    env_jobs.discard(name)
                continue
            if not possible_job:
                continue
            fields = re.split(r"[ \t]+", text, maxsplit=5)
            if len(fields) != 6 or not task.fullmatch(fields[5]) or zone:
                self.expression = None
                self.state = "ambiguous"
                return
            self.jobs.append(index)
            self.expression = " ".join(fields[:5])
        if len(self.jobs) != 1:
            self.expression = None
            self.state = "duplicates" if self.jobs else "absent" if raw is None else "missing"
        else:
            try:
                expression(self.expression)
                self.state = "present"
            except CronError as error:
                self.state = error.code

    def replace(self, value):
        entry = os.fsencode(value + " " + self.command)
        lines = list(self.lines)
        if self.jobs:
            lines[self.jobs[0]] = entry
            for index in reversed(self.jobs[1:]):
                del lines[index]
        else:
            # Before any environment assignments, including CRON_TZ.
            lines.insert(0, entry)
        return b"\n".join(lines)
