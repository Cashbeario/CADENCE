"""What Cadence knows about the world it runs in: the machine, the tools on it, the services it can reach,
and places and accounts the user relies on.

Two halves:
  * a survey: cheap, deterministic facts gathered by looking (OS, shell, timezone, installed programs,
    user folders, memory and disk), refreshed at start-up and once a day;
  * notes: things learned along the way (`env_note`, reflection), e.g. "photos are synced to ~/Pictures/phone"
    or "the NAS is at 192.168.1.20 and is off at night".
Connected MCP servers are added by the runtime when the prompt is rendered, since they change live.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .store import JsonStore, atomic_write

SECTIONS = ("system", "tools", "services", "places", "accounts", "devices", "habits")
SECTION_HELP = {
    "system": "the machine itself: OS, hardware, quirks",
    "tools": "programs and how they are used here",
    "services": "web apps, APIs, servers the user relies on",
    "places": "important folders, files and where things live",
    "accounts": "which accounts exist for what (never secrets)",
    "devices": "other devices: phone, NAS, printers, smart home",
    "habits": "how this environment is used day to day",
}
PROGRAMS = (
    "git", "gh", "python3", "node", "npm", "uv", "docker", "bwrap", "ffmpeg", "pandoc", "libreoffice", "soffice",
    "pdftoppm", "rg", "jq", "curl", "wget", "rsync", "ssh", "code", "google-chrome", "chromium", "firefox",
    "ollama", "lms", "tailscale", "systemctl", "crontab", "notify-send", "xdg-open", "open", "brew", "apt", "dnf", "pacman",
)
USER_DIRS = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "Projects", "Code", "src", "Dropbox", "OneDrive")
SURVEY_TTL = 86400.0
_WORD = re.compile(r"[a-z0-9]{3,}")


def _overlap(a: str, b: str) -> float:
    wa, wb = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


@dataclass
class EnvNote:
    text: str
    section: str = "places"
    source: str = "agent"   # agent | reflection | user
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


def _os_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    if platform.system() == "Darwin":
        return f"macOS {platform.mac_ver()[0]}"
    return f"{platform.system()} {platform.release()}"


def _mem_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return round(int(line.split()[1]) / 1024 / 1024, 1)
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def survey(user_home: Path | None = None) -> dict[str, Any]:
    """Look around. Never raises; never reads file contents, only names and counts."""
    home = Path(user_home or Path.home())
    tz = time.strftime("%Z") or "local"
    try:
        disk = shutil.disk_usage(home)
        free_gb = round(disk.free / 1e9)
    except OSError:
        free_gb = 0
    dirs = {}
    for d in USER_DIRS:
        p = home / d
        if p.is_dir():
            try:
                dirs[d] = sum(1 for _ in p.iterdir())
            except OSError:
                dirs[d] = 0
    return {
        "at": time.time(),
        "os": _os_name(),
        "arch": platform.machine(),
        "cpus": os.cpu_count() or 0,
        "memory_gb": _mem_gb(),
        "disk_free_gb": free_gb,
        "shell": Path(os.environ.get("SHELL", "")).name,
        "timezone": tz,
        "locale": os.environ.get("LANG", ""),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "programs": sorted(p for p in PROGRAMS if shutil.which(p)),
        "user_dirs": dirs,
    }


class Environment:
    def __init__(self, state_dir: Path, user_home: Path | None = None):
        self.notes = JsonStore(Path(state_dir) / "environment.json", EnvNote)
        self._survey_path = Path(state_dir) / "survey.json"
        self.user_home = user_home
        self.facts: dict[str, Any] = {}
        try:
            self.facts = json.loads(self._survey_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.facts = {}

    def refresh(self, force: bool = False) -> dict[str, Any]:
        if force or not self.facts or time.time() - float(self.facts.get("at", 0)) > SURVEY_TTL:
            self.facts = survey(self.user_home)
            atomic_write(self._survey_path, json.dumps(self.facts, indent=2))
        return self.facts

    def note(self, text: str, section: str = "places", source: str = "agent") -> tuple[EnvNote, bool]:
        text = " ".join(str(text).split())[:400]
        if not text:
            raise ValueError("empty note")
        section = section if section in SECTIONS else "places"
        for n in self.notes.all():
            if n.section == section and (n.text.lower() == text.lower() or _overlap(n.text, text) >= 0.7):
                self.notes.update(n, text=text if source == "user" else n.text)
                return n, False
        return self.notes.add(EnvNote(text=text, section=section, source=source)), True

    def forget(self, nid: str) -> bool:
        return self.notes.delete(nid)

    def render(self, services: list[str] | None = None, budget: int = 1800) -> str:
        f = self.facts or {}
        lines = []
        if f:
            hw = ", ".join(x for x in (f.get("arch", ""), f"{f.get('cpus')} CPUs" if f.get("cpus") else "",
                                       f"{f.get('memory_gb')} GB RAM" if f.get("memory_gb") else "",
                                       f"{f.get('disk_free_gb')} GB free" if f.get("disk_free_gb") else "") if x)
            lines.append(f"- Machine: {f.get('os', '?')} ({hw}); shell {f.get('shell') or '?'}; timezone {f.get('timezone', '?')}"
                         + (f"; desktop {f['desktop']}" if f.get("desktop") else ""))
            if f.get("programs"):
                lines.append("- Installed: " + ", ".join(f["programs"]))
            if f.get("user_dirs"):
                lines.append("- User folders: " + ", ".join(f"~/{k} ({v})" for k, v in f["user_dirs"].items()))
        if services:
            lines.append("- Connected services (MCP): " + ", ".join(services))
        for section in SECTIONS:
            notes = [n for n in self.notes.all() if n.section == section]
            if notes:
                lines.append(f"- {section.capitalize()}: " + "; ".join(n.text for n in notes[-12:]))
        text = "\n".join(lines)
        return text if len(text) <= budget else text[:budget].rsplit("\n", 1)[0] + "\n…"

    def as_dict(self) -> dict[str, Any]:
        return {"survey": self.facts, "notes": [asdict(n) for n in self.notes.all()], "sections": SECTION_HELP}
