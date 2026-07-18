from __future__ import annotations

import csv
import hashlib
import re
import shutil
import time
import unicodedata
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

from .index import AppIndex
_BIDI_CODEPOINTS = {
    0x061C,
    0x200E,
    0x200F,
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
}
_UNREAD_SUFFIX = re.compile(r",\s*(\d+)\s+unread messages?$", re.IGNORECASE)
_KIND_SUFFIXES = (", Announcement group",)
_EXPORT_PREFIX = "WhatsApp Chat - "


class CliLike(Protocol):
    def run(self, *args: object, timeout: float | None = None) -> Any: ...
    def json(self, *args: object, timeout: float | None = None) -> Any: ...


class WhatsAppError(RuntimeError):
    """The live WhatsApp state failed a required guard."""


@dataclass(frozen=True)
class WindowCalibration:
    window_id: int
    pid: int
    x: int
    y: int
    width: int
    height: int
    display: int
    focused: bool
    topmost_on_display: bool

    @property
    def origin(self) -> tuple[int, int]:
        return self.x, self.y


@dataclass(frozen=True)
class ChatPreview:
    name: str
    unread: int
    kind: str | None
    preview: str | None
    label: str
    identifier: str | None
    bbox: tuple[float, float, float, float]


@dataclass(frozen=True)
class ExportMessage:
    timestamp: str | None
    sender: str | None
    text: str
    system: bool = False


def strip_bidi(value: str | None) -> str:
    if value is None:
        return ""
    return "".join(char for char in value if ord(char) not in _BIDI_CODEPOINTS)


def normalized_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", strip_bidi(value)).casefold()
    unmarked = "".join(char for char in decomposed if not unicodedata.combining(char))
    recomposed = unicodedata.normalize("NFC", unmarked)
    return " ".join("".join(char if char.isalnum() else " " for char in recomposed).split())


def safe_component(value: str) -> str:
    clean = strip_bidi(value).replace("/", "_").replace("\\", "_").replace("\x00", "")
    clean = clean.strip().strip(".")
    return clean or "unnamed-chat"


def archive_matches_chat(archive: Path, chat: str) -> bool:
    expected = normalized_name(chat)
    actual = normalized_name(archive.name.removeprefix(_EXPORT_PREFIX).removesuffix(".zip"))
    if not expected:
        return False
    return actual == expected or bool(re.fullmatch(rf"{re.escape(expected)} \d+", actual))


def parse_chat_label(label: str) -> tuple[str, int, str | None]:
    clean = strip_bidi(label).strip()
    unread = 0
    match = _UNREAD_SUFFIX.search(clean)
    if match:
        unread = int(match.group(1))
        clean = clean[: match.start()].rstrip()
    kind = None
    for suffix in _KIND_SUFFIXES:
        if clean.casefold().endswith(suffix.casefold()):
            clean = clean[: -len(suffix)].rstrip()
            kind = suffix[2:]
            break
    return clean, unread, kind


def parse_export_text(text: str) -> list[ExportMessage]:
    """Parse common iOS, Android, and Desktop WhatsApp text-export formats."""
    bracketed = re.compile(r"^\[(?P<ts>[^\]]+)]\s(?P<body>.*)$")
    dashed = re.compile(
        r"^(?P<ts>\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4},?\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)\s+-\s+(?P<body>.*)$",
        re.IGNORECASE,
    )
    messages: list[ExportMessage] = []
    for raw_line in text.splitlines():
        match = bracketed.match(raw_line) or dashed.match(raw_line)
        if match:
            body = match.group("body")
            sender, separator, message = body.partition(": ")
            if separator:
                messages.append(ExportMessage(match.group("ts"), sender, message, False))
            else:
                messages.append(ExportMessage(match.group("ts"), None, body, True))
        elif messages:
            previous = messages[-1]
            messages[-1] = ExportMessage(
                previous.timestamp,
                previous.sender,
                previous.text + "\n" + raw_line,
                previous.system,
            )
        elif raw_line:
            messages.append(ExportMessage(None, None, raw_line, True))
    return messages


def _rect_contains(region: tuple[int, int, int, int], bbox: Iterable[float]) -> bool:
    rx, ry, rw, rh = region
    x, y, width, height = tuple(float(value) for value in bbox)
    center_x = x + width / 2
    center_y = y + height / 2
    return rx <= center_x <= rx + rw and ry <= center_y <= ry + rh


class WhatsAppController:
    """Fast, guard-heavy WhatsApp Desktop automation driven by an AppIndex."""

    def __init__(self, cli: CliLike, app_index: AppIndex, allow_focus: bool = False) -> None:
        self.cli = cli
        self.index = app_index
        self.allow_focus = allow_focus
        self._calibration: WindowCalibration | None = None

    def _matching_window(self, windows: list[dict[str, Any]]) -> dict[str, Any] | None:
        needle = self.index.data["app"]["match"].casefold()
        exact_title = self.index.app_name.casefold()
        matches = [
            window
            for window in windows
            if needle in strip_bidi(str(window.get("app", ""))).casefold()
            or needle in strip_bidi(str(window.get("title", ""))).casefold()
        ]
        if not matches:
            return None
        # WhatsApp profile/info panels are separate untitled windows owned by
        # the same app. Always calibrate the exact-titled main window.
        matches.sort(
            key=lambda item: (
                strip_bidi(str(item.get("title", ""))).casefold() != exact_title,
                not bool(item.get("is_on_screen")),
                -float(item.get("bounds", {}).get("w", 0)) * float(item.get("bounds", {}).get("h", 0)),
            )
        )
        return matches[0]

    def calibrate(self) -> WindowCalibration:
        """Place WhatsApp predictably without changing the user's focused app."""
        windows = self.cli.json("windows")
        window = self._matching_window(windows)
        if window is None:
            if not self.allow_focus:
                raise WhatsAppError("WhatsApp is not running; launch it manually or pass --allow-focus")
            self.cli.run("app", "launch", self.index.app_name)
            windows = self.cli.json("windows")
            window = self._matching_window(windows)
            if window is None:
                raise WhatsAppError("WhatsApp launched but no window was found")

        target_display = int(self.index.data["window"].get("display", window.get("display", 1)))
        target_width = self.index.width
        target_height = self.index.height
        # This WindowServer operation repairs both display and position drift
        # without activating WhatsApp or changing the foreground application.
        self.cli.run("window", "center", "--title", self.index.app_name, "--display", target_display)
        # Centering can clamp a tall window to the display work area, so exact
        # calibrated dimensions must be restored after placement.
        self.cli.run("window", "resize", "--title", self.index.app_name, "--pos", f"{target_width},{target_height}")

        windows = self.cli.json("windows")
        window = self._matching_window(windows)
        if window is None:
            raise WhatsAppError("WhatsApp window disappeared during calibration")
        bounds = window["bounds"]
        if int(round(bounds["w"])) != target_width or int(round(bounds["h"])) != target_height:
            raise WhatsAppError(f"Calibration failed: expected {target_width}x{target_height}, got {bounds['w']}x{bounds['h']}")
        if int(window.get("display", 0)) != target_display:
            raise WhatsAppError(f"Calibration failed: WhatsApp is not on display {target_display}")
        if not bool(window.get("topmost_on_display")):
            raise WhatsAppError("Calibration failed: WhatsApp is obscured on its display; OCR would be unsafe")
        calibration = WindowCalibration(
            window_id=int(window["window_id"]),
            pid=int(window["owner_pid"]),
            x=int(round(bounds["x"])),
            y=int(round(bounds["y"])),
            width=int(round(bounds["w"])),
            height=int(round(bounds["h"])),
            display=int(window["display"]),
            focused=bool(window.get("is_focused")),
            topmost_on_display=bool(window.get("topmost_on_display")),
        )
        self._calibration = calibration
        return calibration

    def calibration(self) -> WindowCalibration:
        return self._calibration or self.calibrate()

    def elements(self) -> list[dict[str, Any]]:
        value = self.cli.json("elements", "--app", self.index.app_name)
        if not isinstance(value, list):
            raise WhatsAppError("kernel-cli elements returned a non-list")
        return value

    def target(self, key: str, elements: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        spec = self.index.data["targets"][key]
        candidates = elements if elements is not None else self.elements()
        for element in candidates:
            if spec.get("identifier") and element.get("identifier") != spec["identifier"]:
                continue
            if spec.get("role") and element.get("role") != spec["role"]:
                continue
            if spec.get("label") and strip_bidi(str(element.get("label", ""))).casefold() != str(spec["label"]).casefold():
                continue
            return element
        return None

    def _window_id_at(self, point: tuple[int, int]) -> int:
        calibration = self.calibration()
        candidates = []
        for window in self.cli.json("windows"):
            if int(window.get("owner_pid", -1)) != calibration.pid:
                continue
            bounds = window.get("bounds") or {}
            x, y = float(bounds.get("x", 0)), float(bounds.get("y", 0))
            width, height = float(bounds.get("w", 0)), float(bounds.get("h", 0))
            if x <= point[0] <= x + width and y <= point[1] <= y + height:
                candidates.append((width * height, int(window["window_id"])))
        return min(candidates, default=(0, calibration.window_id))[1]

    def _click_background(self, point: tuple[int, int]) -> None:
        window_id = self._window_id_at(point)
        self.cli.run(
            "click",
            point[0],
            point[1],
            "--skylight",
            "--app",
            self.index.app_name,
            "--window",
            window_id,
        )

    def _key_background(self, key: str) -> None:
        self.cli.run("key", "--pid", self.calibration().pid, key)

    def _scroll_background(self, direction: str, amount: int, anchor: str) -> None:
        point = self.index.anchor(anchor, self.calibration().origin)
        # Catalyst ignores CGEventPostToPid wheel events. A position-scoped
        # scroll routes to the WhatsApp window under that calibrated point and,
        # unlike a click or app switch, does not change the frontmost app.
        self.cli.run("scroll", direction, "--amount", amount, "--at", f"{point[0]},{point[1]}")

    def _press_label(self, label: str) -> None:
        self.cli.run("ax-press", strip_bidi(label), "--app", self.index.app_name)

    def _perform_ax_action(self, element: dict[str, Any], action: str) -> None:
        target_id = element.get("identifier") or f"ax:{element.get('role', '')}::{element.get('label', '')}"
        self.cli.run("act", "--app", self.index.app_name, "--verb", "action", "--value", action, target_id)

    def _scroll_chat_page(self, direction: str) -> None:
        action = {"up": "AXScrollUpByPage", "down": "AXScrollDownByPage"}.get(direction)
        if action is None:
            raise ValueError(f"Unsupported chat-list scroll direction: {direction}")
        calibration = self.calibration()
        region = self.index.region("chat_list", calibration.origin)
        for element in self.elements():
            bbox = element.get("bbox")
            actions = element.get("actions") or []
            if (
                element.get("role") == "AXButton"
                and isinstance(bbox, list)
                and len(bbox) == 4
                and _rect_contains(region, bbox)
                and action in actions
            ):
                self._perform_ax_action(element, action)
                return
        raise WhatsAppError(f"No visible chat row supports {action}")

    def _scroll_profile_page(self, direction: str) -> None:
        action = {"up": "AXScrollUpByPage", "down": "AXScrollDownByPage"}.get(direction)
        if action is None:
            raise ValueError(f"Unsupported profile scroll direction: {direction}")
        region = self.index.region("profile_body", self.calibration().origin)
        for element in self.elements():
            bbox = element.get("bbox")
            if (
                isinstance(bbox, list)
                and len(bbox) == 4
                and _rect_contains(region, bbox)
                and action in (element.get("actions") or [])
            ):
                self._perform_ax_action(element, action)
                return
        raise WhatsAppError(f"No visible profile element supports {action}")

    def reset_view(self) -> None:
        """Return to the normal chat list using background-safe actions."""
        elements = self.elements()
        if self.target("without_media", elements):
            self._key_background("escape")
            elements = self.elements()
        done = self.target("done", elements)
        if done:
            # Catalyst reports AXPress success before the child profile window
            # finishes closing. Give the semantic action a short grace period,
            # then use the window-scoped click only if Done is still present.
            self._press_label(str(done["label"]))
            time.sleep(0.25)
            elements = self.elements()
            done = self.target("done", elements)
            fallback = self.index.data["targets"]["done"].get("fallback")
            if done and fallback:
                try:
                    self._click_background((self.calibration().x + int(fallback[0]), self.calibration().y + int(fallback[1])))
                except Exception:
                    pass
                time.sleep(0.15)
            elements = self.elements()
            if self.target("done", elements):
                raise WhatsAppError("Unable to close WhatsApp profile window in the background")
        clear_search = self.target("clear_search", elements)
        if clear_search:
            self._press_label(str(clear_search["label"]))
        chats = self.target("chats", self.elements())
        if chats:
            self._press_label(str(chats["label"]))

    def inbox(self, reset: bool = True) -> list[ChatPreview]:
        calibration = self.calibration()
        if reset:
            self.reset_view()
        elements = self.elements()
        region = self.index.region("chat_list", calibration.origin)
        previews: list[ChatPreview] = []
        seen: set[str] = set()
        for element in elements:
            bbox = element.get("bbox")
            if element.get("role") != "AXButton" or not isinstance(bbox, list) or len(bbox) != 4:
                continue
            if not _rect_contains(region, bbox) or float(bbox[3]) < 50:
                continue
            if element.get("identifier") not in (None, "ChatListSearchView_ChatResult"):
                continue
            label = strip_bidi(str(element.get("label", ""))).strip()
            name, unread, kind = parse_chat_label(label)
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            previews.append(
                ChatPreview(
                    name=name,
                    unread=unread,
                    kind=kind,
                    preview=strip_bidi(element.get("value")) or None,
                    label=label,
                    identifier=element.get("identifier"),
                    bbox=tuple(float(value) for value in bbox),
                )
            )
        previews.sort(key=lambda chat: chat.bbox[1])
        return previews

    def _verify_header(self, chat: str) -> dict[str, Any]:
        header = self.target("header")
        if not header:
            raise WhatsAppError("No active WhatsApp chat header found")
        actual = strip_bidi(str(header.get("label", ""))).strip()
        if actual.casefold() != strip_bidi(chat).strip().casefold():
            raise WhatsAppError(f"Header guard failed: expected {chat!r}, got {actual!r}")
        return header

    def select_chat(self, chat: str, max_scroll_pages: int = 20) -> dict[str, Any]:
        """Select an exact chat without moving keyboard focus away from the user."""
        self.calibration()
        self.reset_view()
        requested = strip_bidi(chat).strip().casefold()

        # WhatsApp omits the selected row from its chat-list AX buttons. Its
        # header remains available and is the strongest exact-match guard.
        header = self.target("header")
        if header and strip_bidi(str(header.get("label", ""))).strip().casefold() == requested:
            return header

        def scan() -> tuple[dict[str, Any] | None, tuple[str, ...]]:
            previews = self.inbox(reset=False)
            match = next((preview for preview in previews if preview.name.casefold() == requested), None)
            if match:
                self._press_label(match.label)
                return self._verify_header(chat), ()
            return None, tuple(preview.name.casefold() for preview in previews)

        match, fingerprint = scan()
        if match:
            return match

        # The Chats tab retains its last list offset. Find the top first, then
        # sweep down. PID-targeted scrolling never steals keyboard focus.
        pages_seen = {fingerprint} if fingerprint else set()
        for _ in range(max_scroll_pages):
            self._scroll_chat_page("up")
            time.sleep(0.12)
            match, fingerprint = scan()
            if match:
                return match
            if not fingerprint or fingerprint in pages_seen:
                break
            pages_seen.add(fingerprint)

        pages_seen = {fingerprint} if fingerprint else set()
        for _ in range(max_scroll_pages):
            self._scroll_chat_page("down")
            time.sleep(0.12)
            match, fingerprint = scan()
            if match:
                return match
            if not fingerprint or fingerprint in pages_seen:
                break
            pages_seen.add(fingerprint)
        raise WhatsAppError(f"Chat not found in the background-scanned chat list: {chat}")

    def read_chat(self, chat: str, pages: int = 1) -> dict[str, Any]:
        if pages < 1:
            raise ValueError("pages must be at least 1")
        self.select_chat(chat)
        calibration = self.calibration()
        region = self.index.region("message_body", calibration.origin)
        region_arg = ",".join(str(value) for value in region)
        results: list[dict[str, Any]] = []
        fingerprints: set[str] = set()
        scrolls = 0
        try:
            for page_number in range(1, pages + 1):
                rows = self.cli.json("read-text", "--region", region_arg)
                if not isinstance(rows, list):
                    raise WhatsAppError("read-text returned a non-list")
                rows = sorted(rows, key=lambda row: (float(row.get("y", 0)), float(row.get("x", 0))))
                fingerprint = hashlib.sha256("\n".join(str(row.get("text", "")) for row in rows).encode()).hexdigest()
                if fingerprint in fingerprints:
                    break
                fingerprints.add(fingerprint)
                results.append({"page": page_number, "fingerprint": fingerprint, "rows": rows})
                if page_number < pages:
                    self._scroll_background("up", 25, "message_scroll")
                    scrolls += 1
                    time.sleep(0.12)
        finally:
            if scrolls:
                self._scroll_background("down", 100, "message_scroll")
        return {"chat": chat, "source": "targeted_ocr", "region": region, "pages": results}

    def _open_export_target(self, chat: str) -> tuple[dict[str, Any], dict[str, Any]]:
        self.select_chat(chat)
        self.cli.run("act", "--app", self.index.app_name, "--verb", "press", self.index.data["targets"]["header"]["identifier"])
        for _ in range(5):
            elements = self.elements()
            export_target = self.target("export_chat", elements)
            if export_target:
                done = self.target("done", elements)
                if done and export_target.get("bbox") and done.get("bbox"):
                    export_bottom = float(export_target["bbox"][1]) + float(export_target["bbox"][3])
                    done_top = float(done["bbox"][1])
                    if export_bottom + 12 >= done_top:
                        self._scroll_profile_page("down")
                        continue
                return export_target, done or {}
            self._scroll_profile_page("down")
            time.sleep(0.1)
        raise WhatsAppError("Export chat did not become visible after bounded profile scrolling")

    def probe_export(self, chat: str, open_prompt: bool = False) -> dict[str, Any]:
        try:
            export_target, _ = self._open_export_target(chat)
            result: dict[str, Any] = {
                "chat": chat,
                "header_verified": True,
                "export_target": export_target,
                "prompt_opened": False,
            }
            if open_prompt:
                self._press_label(str(export_target["label"]))
                prompt = self.target("without_media")
                if not prompt:
                    raise WhatsAppError("No media-choice prompt appeared; export may have started directly")
                result["prompt_opened"] = True
                result["without_media"] = prompt
                self._key_background("escape")
            return result
        finally:
            self._best_effort_reset()

    def _best_effort_reset(self) -> None:
        try:
            self.reset_view()
        except Exception:
            # Cleanup must not replace the original guarded-workflow result.
            pass

    @staticmethod
    def _zip_snapshot(downloads: Path) -> dict[Path, int]:
        return {path: path.stat().st_mtime_ns for path in downloads.glob(f"{_EXPORT_PREFIX}*.zip") if path.is_file()}

    @staticmethod
    def _new_zip(downloads: Path, before: dict[Path, int]) -> Path | None:
        candidates = []
        for path in downloads.glob(f"{_EXPORT_PREFIX}*.zip"):
            try:
                mtime = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            if path not in before or mtime > before[path]:
                candidates.append((mtime, path))
        return max(candidates, default=(0, None))[1]

    def export_chat(
        self,
        chat: str,
        wiki_root: str | Path,
        downloads: str | Path | None = None,
        timeout: float = 30.0,
        force: bool = False,
    ) -> dict[str, Any]:
        root = Path(wiki_root).expanduser()
        exports = root / "raw" / "exports"
        quarantine = root / "raw" / "quarantine"
        chat_dir = exports / safe_component(chat)
        existing = chat_dir / "_chat.txt"
        if existing.exists() and not force:
            return {"chat": chat, "status": "already_exported", "chat_file": str(existing)}
        exports.mkdir(parents=True, exist_ok=True)
        quarantine.mkdir(parents=True, exist_ok=True)
        downloads_dir = Path(downloads).expanduser() if downloads else Path.home() / "Downloads"
        before = self._zip_snapshot(downloads_dir)
        try:
            export_target, _ = self._open_export_target(chat)
            self._press_label(str(export_target["label"]))
            prompt = self.target("without_media")
            if prompt:
                self._press_label(str(prompt["label"]))

            deadline = time.monotonic() + timeout
            archive: Path | None = None
            while time.monotonic() < deadline:
                archive = self._new_zip(downloads_dir, before)
                if archive:
                    try:
                        with zipfile.ZipFile(archive) as zip_file:
                            if any(Path(name).name == "_chat.txt" for name in zip_file.namelist()):
                                break
                    except (OSError, zipfile.BadZipFile):
                        pass
                time.sleep(0.2)
            else:
                raise WhatsAppError(f"No complete WhatsApp export appeared within {timeout:g}s")
        finally:
            self._best_effort_reset()
        if archive is None:
            raise WhatsAppError("Export archive detection failed")

        if not archive_matches_chat(archive, chat):
            destination = quarantine / f"suspect-{int(time.time())}-{archive.name}"
            shutil.move(str(archive), destination)
            raise WhatsAppError(f"Archive name did not match {chat!r}; moved to {destination}")

        with zipfile.ZipFile(archive) as zip_file:
            chat_entry = next((name for name in zip_file.namelist() if Path(name).name == "_chat.txt"), None)
            if chat_entry is None:
                raise WhatsAppError("Export archive has no _chat.txt")
            chat_bytes = zip_file.read(chat_entry)
        digest = hashlib.sha256(chat_bytes).hexdigest()
        for other in exports.glob("*/_chat.txt"):
            if other == existing:
                continue
            if hashlib.sha256(other.read_bytes()).hexdigest() == digest:
                destination = quarantine / f"duplicate-{int(time.time())}-{archive.name}"
                shutil.move(str(archive), destination)
                raise WhatsAppError(f"Duplicate chat content matched {other}; archive moved to {destination}")

        chat_dir.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(chat_bytes)
        destination_zip = exports / archive.name
        if destination_zip.exists():
            destination_zip = exports / f"{archive.stem}-{int(time.time())}.zip"
        shutil.move(str(archive), destination_zip)
        line_count = len(chat_bytes.splitlines())
        manifest = exports / "manifest.tsv"
        new_manifest = not manifest.exists()
        with manifest.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            if new_manifest:
                writer.writerow(("timestamp", "chat", "lines", "sha256", "zip", "chat_file"))
            writer.writerow(
                (
                    datetime.now(timezone.utc).isoformat(),
                    chat,
                    line_count,
                    digest,
                    destination_zip,
                    existing,
                )
            )
        return {
            "chat": chat,
            "status": "exported",
            "lines": line_count,
            "sha256": digest,
            "zip": str(destination_zip),
            "chat_file": str(existing),
        }

    def reply(self, chat: str, text: str, send: bool = False) -> dict[str, Any]:
        header = self.select_chat(chat)
        if not send:
            return {
                "chat": chat,
                "status": "dry_run",
                "header": strip_bidi(str(header.get("label", ""))),
                "text": text,
                "sent": False,
            }
        self.cli.run("ax-set", "Compose message", text, "--app", self.index.app_name)
        composer = self.target("composer")
        if not composer or str(composer.get("value") or "") != text:
            raise WhatsAppError("Composer verification failed; refusing to send")
        self._key_background("enter")
        time.sleep(0.15)
        composer = self.target("composer")
        if not composer or str(composer.get("value") or "") == text:
            raise WhatsAppError("Send verification failed: composer did not clear")
        return {"chat": chat, "status": "sent", "text": text, "sent": True}


def find_chat_file(wiki_root: str | Path, chat: str) -> Path:
    exports = Path(wiki_root).expanduser() / "raw" / "exports"
    direct = exports / safe_component(chat) / "_chat.txt"
    if direct.exists():
        return direct
    expected = normalized_name(chat)
    for candidate in exports.glob("*/_chat.txt"):
        if normalized_name(candidate.parent.name) == expected:
            return candidate
    raise FileNotFoundError(f"No verified _chat.txt export found for {chat!r}")


def history(wiki_root: str | Path, chat: str, limit: int = 50) -> dict[str, Any]:
    path = find_chat_file(wiki_root, chat)
    messages = parse_export_text(path.read_text(encoding="utf-8-sig", errors="replace"))
    selected = messages[-limit:] if limit > 0 else messages
    return {
        "chat": chat,
        "source": str(path),
        "total": len(messages),
        "messages": [asdict(message) for message in selected],
    }
