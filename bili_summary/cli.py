"""CLI for preparing data, previewing reports, and running the weekday job."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
from functools import partial
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from time import sleep

from .bilibili import Bilibili
from .feishu import Feishu
from .report import render_report, summarize, validate_report
from .store import open_store, read_store, set_delivery
from .workflow import Workflow, diagnostic, in_schedule, local_now, tag_for

LOG = logging.getLogger("bili_summary")


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"需要配置 {name}")
    return value


def settings(prefix, names):
    keys = [f"{prefix}_{name}" for name in names]
    missing = [key for key in keys if not os.environ.get(key, "").strip()]
    if missing:
        if len(missing) < len(keys):
            LOG.warning("等待配置 %s", ", ".join(missing))
        return None
    return [required(key) for key in keys]


def execute(args, day, wait):
    uid = required("BILI_UID")
    cached = getattr(args, "from_cache", False)
    source = None if cached else Bilibili(required("BILI_COOKIE"), uid)
    make_report = sender = None
    chat_id = ""
    if args.stage != "subtitles":
        model = settings("MODEL", ["BASE_URL", "API_KEY", "ID"])
        if model:
            make_report = partial(summarize, base_url=model[0], api_key=model[1], model_id=model[2])
    if args.stage == "send":
        feishu = settings("FEISHU", ["APP_ID", "APP_SECRET", "CHAT_ID"])
        if feishu:
            sender = Feishu(*feishu)
            chat_id = feishu[2]
    with open_store(args.data_dir, uid) as db:
        flow = Workflow(db, args.data_dir, source, make_report, sender, chat_id)
        outcomes = flow.run_day(day, args.stage, wait, cached_only=cached)
    statuses = set(outcomes.values())
    if statuses & {"failed", "delivery_unknown", "awaiting_subtitles"}:
        return 1
    if statuses & {"awaiting_model", "awaiting_feishu"}:
        return 2
    return 0


def schedule(args):
    """Bound transient retries to the current evening's window."""
    last = None
    retry_at = None
    LOG.info("等待周一至周五 23:00（Asia/Taipei）")
    while True:
        now = local_now()
        if in_schedule(now) and last != now.date() and (retry_at is None or now >= retry_at):
            try:
                code = execute(args, now.date(), True)
                if code in (0, 2):  # Deferred configuration requires operator input.
                    last = now.date()
                else:
                    LOG.error("%s 本次仍有待处理项，请查看 status", now.date())
            except Exception as exc:
                LOG.error("%s 调度失败 (%s)，可用 run --date 重试", now.date(), diagnostic(exc))
            retry_at = local_now() + timedelta(minutes=5)
        sleep(15)


def preview(path, output):
    sample = json.loads(path.read_text(encoding="utf-8"))
    report = validate_report(sample["report"], sample["segments"])
    output.mkdir(parents=True, exist_ok=True)
    for image in render_report(sample["title"], date.fromisoformat(sample["date"]), report, output):
        print(image.resolve())


def main(argv=None):
    os.umask(0o077)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    LOG.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(description="从作者私密投稿生成飞书复盘图")
    parser.add_argument("--data-dir", type=Path, default=Path("data"),
                        help="本地私密数据目录（默认 ./data）")
    sub = parser.add_subparsers(dest="command", required=True)
    once = sub.add_parser("run", help="检查指定日期的投稿，默认今天")
    once.add_argument("--date", type=date.fromisoformat)
    once.add_argument("--wait-subtitles", action="store_true", help="当晚等候字幕到 23:45")
    once.add_argument("--from-cache", action="store_true", help="使用该日已缓存的字幕，不访问 B 站")
    timer = sub.add_parser("schedule", help="在前台运行工作日 23:00 调度器")
    for p in (once, timer):
        p.add_argument("--stage", choices=("subtitles", "render", "send"), default="send",
                       help="停在指定阶段，默认 send")
    sample = sub.add_parser("preview", help="用示例或准备好的 JSON 离线出图")
    sample.add_argument("--input", type=Path, default=Path(__file__).with_name("demo.json"))
    sample.add_argument("--output", type=Path, default=Path("preview"))
    sub.add_parser("status", help="列出稿件进度和发送回执")
    export = sub.add_parser("export", help="导出指定稿件的时间戳字幕和已生成的报告")
    export.add_argument("--bvid", required=True)
    export.add_argument("--output", type=Path, required=True)
    resolve = sub.add_parser("resolve-delivery", help="人工核对群记录后解除不确定状态")
    resolve.add_argument("--bvid", required=True)
    resolution = resolve.add_mutually_exclusive_group(required=True)
    resolution.add_argument("--message-id", help="已确认送达的飞书消息 ID")
    resolution.add_argument("--not-delivered", action="store_true", help="已核对群聊并确认未送达")

    args = parser.parse_args(argv)
    try:
        if args.command == "preview":
            preview(args.input, args.output)
            return 0
        if args.command == "schedule":
            return schedule(args)
        if args.command == "run":
            return execute(args, args.date or local_now().date(), args.wait_subtitles)
        if args.command in {"status", "export"}:
            if not (args.data_dir / "workflow.sqlite3").exists():
                if args.command == "status":
                    return 0
                raise ValueError("该稿件暂无缓存")
            with read_store(args.data_dir) as db:
                if args.command == "export":
                    job = db.execute("SELECT * FROM jobs WHERE bvid=?", (args.bvid,)).fetchone()
                    if job is None or not job["segments"]:
                        raise ValueError("该稿件暂无已读取的字幕")
                    bundle = {"date": job["day"], "title": job["title"],
                              "segments": json.loads(job["segments"]), "report": json.loads(job["report"] or "null")}
                    with args.output.open("x", encoding="utf-8") as f:
                        json.dump(bundle, f, ensure_ascii=False, indent=2)
                    return 0
                rows = db.execute("""SELECT j.day,j.bvid,j.status,d.chat,d.status delivery_status,d.message_id
                                     FROM jobs j LEFT JOIN deliveries d USING(bvid) ORDER BY j.day,j.bvid""")
                for row in rows:
                    print(json.dumps(dict(row), ensure_ascii=False))
                return 0
        with open_store(args.data_dir, required("BILI_UID")) as db:
            chat = required("FEISHU_CHAT_ID")
            row = db.execute("SELECT status FROM deliveries WHERE bvid=? AND chat=?",
                             (args.bvid, chat)).fetchone()
            if not row or row["status"] not in {"sending", "unknown"}:
                raise ValueError("该稿件在此群没有需要核对的发送记录")
            if args.message_id is not None and not args.message_id.strip():
                raise ValueError("消息 ID 不能为空")
            set_delivery(db, args.bvid, chat, "sent" if args.message_id else "ready", args.message_id)
            db.execute("UPDATE jobs SET status=? WHERE bvid=?",
                       ("sent" if args.message_id else "images_ready", args.bvid))
            return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError, KeyError, sqlite3.Error) as exc:
        # Keep raw third-party messages and private payloads out of scheduler logs.
        message = str(exc)
        if message.startswith(("需要配置 ", "另一个任务", "该数据目录", "该日期", "该稿件", "消息 ID")):
            print(message, file=sys.stderr)
        else:
            print(f"任务失败 ({diagnostic(exc)})，请核对配置、凭据、来源访问和数据文件。", file=sys.stderr)
        return 1
