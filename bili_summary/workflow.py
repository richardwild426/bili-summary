from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time
from pathlib import Path
from time import sleep
from zoneinfo import ZoneInfo

from .bilibili import BilibiliError, SubtitlePending
from .feishu import DeliveryUnknown, FeishuError
from .report import ModelServiceError, ReportFormatError, render_report, validate_report
from .store import checkpoint, delivery, set_delivery

TZ = ZoneInfo("Asia/Taipei")
START = time(23, 0)
END = time(23, 45)
BV_ID = re.compile(r"BV[A-Za-z0-9]{10}")
DEFAULT_TAG = "#投资/每日复盘"
UP_TAGS = (("作手海峡", "#投资/每日复盘/作手海峡"),
           ("鳄鱼派", "#投资/每日复盘/鳄鱼派"))
LOG = logging.getLogger("bili_summary")


def tag_for(title: str, up_name: str = "") -> str:
    for keyword, tag in UP_TAGS:
        if keyword in title or keyword in up_name:
            return tag
    return DEFAULT_TAG


def diagnostic(exc):
    # Our service adapters expose fixed stage labels and numeric status codes.
    # Generic library messages may contain a private URL or response body.
    if isinstance(exc, (BilibiliError, FeishuError, DeliveryUnknown, ReportFormatError, ModelServiceError)):
        return str(exc)
    return type(exc).__name__


def local_now():
    return datetime.now(TZ)


def in_schedule(now: datetime) -> bool:
    local = now.astimezone(TZ)
    return local.weekday() < 5 and START <= local.time() <= END


class Workflow:
    def __init__(self, db, root: Path, source, make_report=None, sender=None,
                 chat_id="", render=render_report):
        self.db = db
        self.root = root
        self.source = source
        self.make_report = make_report
        self.sender = sender
        self.chat_id = chat_id
        self.render = render

    def process(self, video, day: date, stage: str) -> str:
        bvid = video["bvid"]
        job = self.db.execute("SELECT * FROM jobs WHERE bvid=?", (bvid,)).fetchone()
        if stage == "send" and self.chat_id:
            receipt = delivery(self.db, bvid, self.chat_id)
            if receipt["status"] == "sent":
                return "already_sent"
            if receipt["status"] in {"sending", "unknown"}:
                return "delivery_unknown"

        if job["segments"] is None:
            try:
                segments = self.source.subtitles(bvid)
            except SubtitlePending:
                checkpoint(self.db, bvid, "awaiting_subtitles")
                return "awaiting_subtitles"
            if not segments:
                raise ValueError("Empty subtitle result")
            checkpoint(self.db, bvid, "subtitles_ready", segments=segments)
        else:
            segments = json.loads(job["segments"])
        if stage == "subtitles":
            return "subtitles_ready"

        if job["report"] is None:
            if self.make_report is None:
                checkpoint(self.db, bvid, "awaiting_model")
                return "awaiting_model"
            report = self.make_report(job["title"], day, segments, tag=tag_for(job["title"]))
            validate_report(report, segments)
            checkpoint(self.db, bvid, "summary_ready", report=report)
        else:
            report = json.loads(job["report"])

        paths = [self.root / path for path in json.loads(job["images"] or "[]")]
        if not paths or not all(path.is_file() and path.stat().st_size for path in paths):
            dest = self.root / "reports" / day.isoformat() / bvid
            dest.mkdir(parents=True, exist_ok=True)
            paths = self.render(job["title"], day, report, dest, tag=tag_for(job["title"]))
            if not paths or not all(p.is_file() and p.stat().st_size for p in paths):
                raise ValueError("Renderer produced no images")
            checkpoint(self.db, bvid, "images_ready",
                       images=[str(p.relative_to(self.root)) for p in paths])
        if stage == "render":
            return "images_ready"
        if self.sender is None:
            checkpoint(self.db, bvid, "awaiting_feishu")
            return "awaiting_feishu"

        # Persist intent before the remote side effect. A crash after this point
        # needs reconciliation, even if the platform's de-duplication window expired.
        set_delivery(self.db, bvid, self.chat_id, "sending")
        try:
            mid = self.sender.send(job["title"], paths, receipt["request_id"])
        except DeliveryUnknown:
            set_delivery(self.db, bvid, self.chat_id, "unknown")
            return "delivery_unknown"
        except FeishuError:
            set_delivery(self.db, bvid, self.chat_id, "ready")
            raise
        if not mid:
            set_delivery(self.db, bvid, self.chat_id, "unknown")
            return "delivery_unknown"
        set_delivery(self.db, bvid, self.chat_id, "sent", mid)
        checkpoint(self.db, bvid, "sent")
        return "sent"

    def run_day(self, day: date, stage: str, wait=False, now=local_now, pause=sleep, *, cached_only=False):
        # Discovery must succeed in full before an empty list is a valid outcome.
        if cached_only:
            videos = self.db.execute("""SELECT bvid,title,segments IS NOT NULL AS has_subtitles FROM jobs
                                        WHERE day=? ORDER BY rowid""",
                                     (day.isoformat(),)).fetchall()
            if not videos:
                raise ValueError("该日期没有已缓存的字幕")
        else:
            videos = self.source.discover(day)
        for video in videos:
            if not BV_ID.fullmatch(video["bvid"]) or not video["title"].strip():
                raise ValueError("Invalid video metadata")
        if not videos:
            LOG.info("%s no_posts", day)
            return {}
        for video in videos:
            self.db.execute("INSERT OR IGNORE INTO jobs (bvid,day,title,status) VALUES (?,?,?,'discovered')",
                            (video["bvid"], day.isoformat(), video["title"]))

        outcomes = {}
        deadline = datetime.combine(day, END, tzinfo=TZ)
        while videos:
            pending = []
            for video in videos:
                bvid = video["bvid"]
                if cached_only and not video["has_subtitles"]:
                    outcomes[bvid] = "awaiting_subtitles"
                    LOG.warning("%s %s 缓存中没有字幕，需从 B 站补取", day, bvid)
                    continue
                try:
                    status = self.process(video, day, stage)
                except Exception as exc:
                    # Raw HTTP or model exceptions can contain private response content.
                    status = "failed"
                    checkpoint(self.db, bvid, "failed")
                    LOG.error("%s %s failed (%s)", day, bvid, diagnostic(exc))
                outcomes[bvid] = status
                LOG.info("%s %s %s", day, bvid, status)
                if status == "awaiting_subtitles":
                    pending.append(video)
            instant = now()
            remaining = (deadline - instant).total_seconds()
            if not wait or not pending or not in_schedule(instant) or instant.date() != day or remaining <= 0:
                break
            pause(min(300, remaining))
            if now().replace(second=0, microsecond=0) > deadline:
                break
            videos = pending
        return outcomes
