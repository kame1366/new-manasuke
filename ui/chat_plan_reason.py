"""Read-only answers about the saved plan allocation."""

import re
from datetime import timedelta

from domain.time_rules import to_jst
from repositories.plan_repository import PlanRepository
from repositories.reflection_repository import ReflectionRepository
from services.remaining_study_service import study_date
from ui.chat_schedule import _requested_day
from ui.chat_scope import normalize


def reason_reply(*, message, participant_id, db_path, status, targets, today):
    text = normalize(message)
    if not re.search(r"理由|なぜ|なんで|どうして|どういう意図", text):
        return None, False
    named = [target for target in targets.values() if normalize(target.title) in text]
    if not named and not re.search(
        r"計画|予定|配分|曜日?|今日|明日|明後日|\d+[/月]\d+|第\d+版", text
    ):
        return None, False
    if re.search(r"他の人|他人|別の参加者|友達の計画|他ユーザー", text):
        return "自分の学習計画の理由を確認できるよ。", False
    plan = status.active_plan
    version_match = re.search(r"第(\d+)版", text)
    if version_match:
        version = int(version_match[1])
        if plan is None or plan.version_no != version:
            plan = next(
                (p for p in status.future_plans if p.version_no == version), None
            )
        if plan is None:
            return "該当する学習計画が見つからないよ。", False
    future = bool(
        re.search(
            r"(?:明日|あした|\d+[/月]\d+日?)から|適用予定|次の計画|翌日から", text
        )
    )
    try:
        day = _requested_day(text, today, source=True)
    except ValueError:
        return "日付をもう一度教えてね。", False
    if "翌日から" in text:
        day = today + timedelta(days=1)
    if future and not version_match:
        options = [
            p
            for p in status.future_plans
            if day is None or to_jst(p.effective_from).date() == day
        ]
        if len(options) > 1 and day is None:
            return "いつから適用される計画について知りたい？", True
        plan = options[-1] if options else None
    if plan is None:
        return "該当する学習計画が見つからないよ。", False
    repo = PlanRepository(db_path)
    items = repo.list_items(participant_id=participant_id, plan_id=plan.id)
    if named:
        longest = max(len(t.title) for t in named)
        ids = {t.id for t in named if len(t.title) == longest}
        items = [item for item in items if item.study_target_id in ids]
    if day is not None and not future:
        weekday = re.search(r"([月火水木金土日])曜", text)
        if weekday and today.weekday() == "月火水木金土日".index(weekday[1]):
            if any(study_date(item) == today for item in items):
                day = today
        items = [item for item in items if study_date(item) == day]
    if not items:
        return "その日や課題に該当する予定が見つからないよ。", False
    reasons = repo.list_item_reasons(participant_id=participant_id, plan_id=plan.id)
    methods = ReflectionRepository(db_path).plan_methods(participant_id, plan.id)
    for item in items:
        if item.id in methods and item.id in reasons:
            reasons[item.id] += f" 勉強方法の候補には、保存した「{methods[item.id]}」を使ったよ。"
    if named or day is not None and not future:
        if len({(study_date(item), item.study_target_id) for item in items}) > 1:
            if named:
                return "どの日の理由を知りたい？", True
            return "どの課題の理由を知りたい？", True
    if not named and (day is None or future):
        saved = [reasons.get(item.id) for item in items if not item.is_cancelled]
        if not any(saved):
            return (
                "この計画には現在の予定に対応する配分理由が保存されていないよ。",
                False,
            )
        explanations = list(dict.fromkeys(reason for reason in saved if reason))
        message = "保存された計画では、" + "\n".join(explanations[:4])
        if any(reason is None for reason in saved):
            message += "\n一部の予定は変更済みか、理由が保存されていないよ。"
        return message, False
    answers = []
    for item in items:
        if item.is_cancelled:
            explanation = "取り消された予定なので、現在の配分理由はないよ。"
        else:
            explanation = (
                reasons.get(item.id)
                or "変更された予定か、配分理由が保存されていない予定だよ。"
            )
        if explanation not in answers:
            answers.append(explanation)
    return "\n".join(answers), False
