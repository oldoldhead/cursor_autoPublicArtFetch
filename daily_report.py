#!/usr/bin/env python3
"""雜波標案每日監控 — 主程式。"""

from __future__ import annotations

import argparse
import subprocess
import sys
import traceback
from datetime import date

from analyze import is_high_fit
from database import (
    TenderRow,
    count_pending_analysis,
    get_tender,
    init_db,
    list_active_tenders,
    make_tender_id,
    mark_expired_before,
    mark_notified,
    now_iso,
    upsert_tender,
)
from email_template import ReportSummary, build_html, build_subject
from fetch_detail import is_expired_on
from pcc_utils import today_taipei
from search import find_high_relevance_tenders
from send_email import send_failure_alert, send_html_email


def sync_search_results(today: date, use_openai: bool = False) -> tuple[int, int]:
    from analyze import analyze_tender

    found = find_high_relevance_tenders(today)
    new_count = 0
    updated_count = 0

    for item in found:
        tender_id = make_tender_id(item["unit_id"], item["job_number"])
        existing = get_tender(tender_id)
        is_new = existing is None

        ai_analysis = None
        analyzed_at = None
        first_seen = today.isoformat()

        if existing:
            first_seen = existing.first_seen
            ai_analysis = existing.ai_analysis
            analyzed_at = existing.analyzed_at

        if is_new and use_openai:
            ai_analysis = analyze_tender(
                title=item["title"],
                unit_name=item["unit_name"],
                budget=item["budget"],
                method=item["method"],
                location=item["location"],
                deadline=item["deadline"],
                deadline_date=item["deadline_date"],
                today=today,
            )
            analyzed_at = now_iso()
            new_count += 1
        elif not is_new:
            updated_count += 1

        row = TenderRow(
            tender_id=tender_id,
            unit_id=item["unit_id"],
            job_number=item["job_number"],
            title=item["title"],
            unit_name=item["unit_name"],
            budget=item["budget"],
            start_date=item["start_date"],
            deadline=item["deadline"],
            deadline_date=item["deadline_date"],
            is_electronic_bid=item["is_electronic_bid"],
            is_electronic_pickup=item["is_electronic_pickup"],
            url=item["url"],
            method=item["method"],
            location=item["location"],
            relevance_score=item["relevance_score"],
            matched_keywords=item["matched_keywords"],
            ai_analysis=ai_analysis,
            analyzed_at=analyzed_at,
            first_seen=first_seen,
            status="active",
            last_in_report=today.isoformat(),
            notified_at=existing.notified_at if existing else None,
        )
        upsert_tender(row)

    return new_count, updated_count


def build_report_summary(today: date, expired_count: int) -> ReportSummary:
    active = list_active_tenders()
    active = [
        item
        for item in active
        if not is_expired_on(item.deadline_date, today)
    ]

    high_items = [item for item in active if is_high_fit(item.ai_analysis)]
    new_items = [item for item in high_items if not item.notified_at]
    tracking_items = [item for item in high_items if item.notified_at]

    new_items.sort(key=lambda x: (x.deadline_date or date.max, -x.budget))
    tracking_items.sort(key=lambda x: (x.deadline_date or date.max, -x.budget))

    return ReportSummary(
        report_date=today,
        new_items=new_items,
        tracking_items=tracking_items,
        expired_today_count=expired_count,
    )


def commit_database() -> None:
    from config import DB_PATH

    try:
        subprocess.run(
            ["git", "add", str(DB_PATH)],
            check=True,
            capture_output=True,
        )
        status = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            capture_output=True,
        )
        if status.returncode != 0:
            subprocess.run(
                [
                    "git",
                    "commit",
                    "-m",
                    f"chore: update tender database {today_taipei().isoformat()}",
                ],
                check=True,
                capture_output=True,
            )
            print("Database committed to git.")
        else:
            print("Database unchanged, skip git commit.")

        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        push_ref = "HEAD"
        if branch in {"", "HEAD"}:
            origin_head = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"],
                capture_output=True,
                text=True,
            )
            default_branch = "main"
            if origin_head.returncode == 0 and origin_head.stdout.strip():
                default_branch = origin_head.stdout.strip().rsplit("/", 1)[-1]
            push_ref = f"HEAD:{default_branch}"

        push = subprocess.run(
            ["git", "push", "origin", push_ref],
            capture_output=True,
            text=True,
        )
        if push.returncode != 0:
            detail = (push.stderr or push.stdout or "").strip()
            raise RuntimeError(f"git push 失敗，下次排程會重複寄信：{detail}")
        print("Database pushed to origin.")
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise RuntimeError(f"Git commit/push failed: {exc}") from exc


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="雜波標案每日監控")
    parser.add_argument("--dry-run", action="store_true", help="不寄信，只印出摘要")
    parser.add_argument("--skip-search", action="store_true", help="跳過 API 搜尋，只用 DB 資料")
    parser.add_argument(
        "--use-openai",
        action="store_true",
        help="新案使用 OpenAI 分析（預設由 Cursor Agent 分析）",
    )
    parser.add_argument("--skip-email", action="store_true", help="不寄信（同步標案用）")
    parser.add_argument(
        "--allow-pending",
        action="store_true",
        help="允許在仍有待分析標案時寄信",
    )
    parser.add_argument("--commit-db", action="store_true", help="執行後 commit 並 push database")
    args = parser.parse_args()

    init_db()
    today = today_taipei()
    print(f"Report date: {today.isoformat()}")

    expired_ids = mark_expired_before(today)
    print(f"Expired today: {len(expired_ids)}")

    if not args.skip_search:
        print("Searching tenders...")
        new_count, updated_count = sync_search_results(today, use_openai=args.use_openai)
        print(f"Search done: {new_count} new, {updated_count} updated from API")
    else:
        print("Skipped API search.")

    pending = count_pending_analysis()
    if pending:
        print(f"Pending analysis: {pending} case(s)")
    if pending and not args.skip_email and not args.allow_pending:
        print("Abort: 仍有待分析標案。請先執行 Cursor Agent 分析，或加 --allow-pending")
        return 1

    summary = build_report_summary(today, len(expired_ids))
    subject = build_subject(summary)
    html = build_html(summary)

    print(
        f"Report: {len(summary.new_items)} unnotified high-fit, "
        f"{len(summary.tracking_items)} already emailed high-fit, "
        f"{summary.expired_today_count} expired"
    )
    for item in summary.new_items:
        print(f"  notify: {item.tender_id} {item.title[:40]}")

    email_ok = True
    if args.skip_email:
        print("Skipped sending email.")
    elif not summary.new_items:
        print("Skipped sending email: no high-fit tenders that were never emailed.")
    else:
        try:
            send_html_email(subject, html, dry_run=args.dry_run)
            if not args.dry_run:
                mark_notified([item.tender_id for item in summary.new_items])
                print(f"Marked {len(summary.new_items)} tender(s) as emailed.")
        except Exception as exc:
            email_ok = False
            print(f"Email send failed: {type(exc).__name__}: {exc}")
            try:
                send_failure_alert(
                    exc,
                    report_date=today,
                    tenders=[(item.tender_id, item.title) for item in summary.new_items],
                    traceback_text=traceback.format_exc(),
                    dry_run=args.dry_run,
                )
            except Exception as alert_exc:
                print(
                    f"Failure alert also failed: {type(alert_exc).__name__}: {alert_exc}"
                )

    if args.commit_db:
        try:
            commit_database()
        except RuntimeError as exc:
            print(exc)
            return 1

    return 0 if email_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
