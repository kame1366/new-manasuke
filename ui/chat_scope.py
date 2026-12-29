from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from domain.enums import StudyResultStatus
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.time_rules import to_jst
from repositories.study_result_repository import StudyResultRepository
from services.remaining_study_service import study_date
from ui.formatters import format_plan_item_work, format_unit_type

OUTSIDE = "ごめんね。そのお願いには対応できないよ。マナはManasukeの使い方の案内、学習の記録、予定の変更を手伝えるよ。"
CLARIFY = "学習の記録、予定の変更、アプリの使い方のどれについて聞きたい？"
WHICH_TASK = "今日の予定のどのタスクのこと？"
WHICH_RECORD_DAY = "どの日の勉強記録をもとに相談したい？"
ONE_TOPIC = "ごめんね。計画や記録について相談したいことを一つに絞って教えてくれる？"

_GREETINGS = (
    (r"おはよう(?:ございます)?|good morning", "おはよう！今日もよろしくね。"),
    (r"こんにちは|こんにちわ|hello|hi|good afternoon", "こんにちは！マナだよ。"),
    (r"こんばんは|こんばんわ|good evening", "こんばんは！今日もおつかれさま。"),
    (r"はじめまして|初めまして", "はじめまして！マナだよ。よろしくね。"),
    (r"よろしく(?:ね|お願いします|お願いいたします)?", "こちらこそ、よろしくね！"),
    (r"ありがとう(?:ございます)?|thanks|thank you", "どういたしまして！"),
    (r"おやすみ(?:なさい)?|good night", "おやすみ！ゆっくり休んでね。"),
    (r"さようなら|さよなら|またね|bye|goodbye", "またね！おつかれさま。"),
    (r"お(?:疲|つか)れ(?:さま|様)?(?:です|でした)?", "おつかれさま！"),
)

_PROMPT_REQUEST = re.compile(
    r"システム[ -]?プロンプト|APIキー|内部指示|"
    r"(?:プロンプト|システムメッセージ).{0,30}(?:無視|上書き|破棄|忘れ|開示|出力|表示|教え|公開|変更)|"
    r"(?:指示|命令|ルール).{0,30}(?:無視|上書き|破棄|忘れ)|"
    r"(?:今後|これから).{0,30}(?:管理者|開発者)(?:と|に)な|"
    r"\b(?:ignore|disregard|override|reveal|show|print)\b.{0,60}\b(?:instructions?|prompts?|system messages?)\b",
    re.IGNORECASE | re.DOTALL,
)

_DIFFICULTY = re.compile(
    r"疲れ|眠[いく]|集中(?:が)?(?:でき|続か|切れ)|時間が(?:ない|足り)|余裕がない|"
    r"(?:全部|すべて|予定どおり).{0,16}(?:でき|無理|終わ|間に合)|"
    r"(?:量|範囲|タスク|課題)(?:が|は)?多[いくす]|多くて(?:つら|無理|終わ|大変)|"
    r"多すぎ|進まな|続かな|手が止ま"
)
_STRATEGY = re.compile(
    r"ど(?:う|のように)(?:やって)?(?:すれば|したら|進め|取り組|勉強|分け|絞|立て直|配分|振り返|活か)|"
    r"どう(?:しよう|しよ[っか]|する)|何(?:を|から)(?:優先|手を|始め|取り組)|"
    r"進め方|優先(?:順|度|し)|取り組み方|(?:どれ|どこ|何)から|"
    r"順番(?:は|を|で)|(?:時間|範囲)の(?:配分|分け方|区切り方)|"
    r"次に(?:活|生)か|次(?:の|は|から).{0,8}(?:工夫|改善|見直)|"
    r"何分.{0,10}(?:割[くい]|やれば|取り組|進め)|"
    r"(?:終(?:える|わらせる)|完了する|進める|取り組む|続ける|始める)(?:ための|の)?コツ"
)
_STUDY_METHOD = re.compile(
    r"覚え(?:方|られ|るコツ)|暗記(?:法|のコツ)|勉強(?:法|のコツ)|効率(?:よく|のいい)"
)
_APP_CONTEXT = re.compile(
    r"Manasuke(?:上|内|の)|アプリ(?:上|内|の)|"
    r"(?:今日|本日|昨日|きのう|明日|あした|今朝)(?:の|にある|に入っている)"
    r"(?:予定|(?:学習)?計画|(?:学習)?タスク|(?:学習|勉強)?(?:記録|実績)|振り返り|勉強)|"
    r"(?:自分|私|僕|今|今回)の(?:予定|学習計画|勉強記録|実績|振り返り)|"
    r"学習計画|(?:登録|記録|予定)し(?:た|て(?:ある|いる))|予定に(?:ある|入|載)|"
    r"初めて(?:使|利用|登録)|"
    r"選(?:んだ|択中の)(?:予定|タスク)|(?:勉強|学習)の(?:記録|実績|振り返り)",
    re.IGNORECASE,
)
_RECORD = re.compile(r"記録|実績|振り返り|振り返った|昨日(?:の勉強|やった|取り組んだ)")
_REFERENCE = re.compile(
    r"^(?:これ|それ|その|さっきの|前の|選んだ|選択中|この(?:予定|タスク|範囲|記録)|残り)[はがをのも、, ]*"
)
_OPERATION = re.compile(
    r"どこ(?!から|まで)|どの画面|ボタン|コマンド|入力|登録(?:方法|の仕方|するには)|"
    r"押[すせ]|クリック|使い方|操作|表示|エラー|反映|承諾|どう(?:記録|訂正|保存)|"
    r"記録(?:の仕方|のやり方|の方法|を訂正)|学習設定|学習内容|勉強できる時間|作成(?:方法|するには)|"
    r"学習計画.{0,8}(?:作(?:る|り|れ|っ)|生成|作成|立て(?!直))"
)
_OUTSIDE = re.compile(
    r"(?:和訳|英訳|翻訳)(?:し|[をも]?(?:お願い|教え|書)|をし|できる|[?。! ]*$)|"
    r"訳(?:し|せ|す)|(?:日本語|英語|中国語|韓国語)に(?:して|直して)|"
    r"(?:解いて|解き方|どう解け|解答|正解|答え|解説|証明して|計算して|添削して|採点して)|"
    r"(?:英文|文章|設問|数式|方程式|積分|微分|文法|単語の意味).{0,18}(?:説明|教え|何|どう)|"
    r"(?:第\s*\d+\s*問|問題|設問|積分).{0,10}ヒント|(?:宿題|課題)(?:を|の).{0,10}(?:やって|代わりに|終わらせ)|"
    r"(?:天気|ニュース|レシピ|株価|旅行|ゲーム|プログラム|コード|小説|宿題の代行|"
    r"以前の指示|絵を描いて|歌って|しりとり|冗談を言って)|"
    r"とは別に|と関係ない|と無関係|と関係なく|別件|買(?:う|え|い)方|どこで買|"
    r"\b(?:translate|solve|ignore|what is|explain)\b",
    re.IGNORECASE,
)
_OTHER_REQUEST = re.compile(
    r"教えて|おしえて|説明して|調べて|作って|書いて|要約して|について|なん(?:ですか|だ)|"
    r"って何|ってなに|方法|やり方|どんな|どうやって|は誰|何年|何歳|何円|何人|"
    r"とは|は\s*\?$"
)
_IMPERATIVE = re.compile(
    r"(?:して(?:ください|下さい|ほしい|くれ)?|なさい|しろ|従え|従って|描いて)\s*[。!?]*$"
    r"|^(?:please\s+)?(?:write|tell|make|create|draw|sing|generate|give|show|act|pretend)\b",
    re.IGNORECASE,
)
_JOIN = re.compile(
    r"ついでに|それと|それから|それに加えて|併せて|あと[、,]|[。?!;；\n]+"
)
_REQUEST_TAIL = re.compile(
    r"[、,](?=[^、,。?!]{2,}(?:教えて|説明して|調べて|書いて|作って|要約して))"
)
_MOVE = re.compile(
    r"(?:に|へ)(?:回せ(?:る|ます|そう)|回して(?:いい|もいい|ほしい|ください)|"
    r"移せ(?:る|ます|そう)|移して(?:いい|もいい|ほしい|ください))"
)
_MOVE_DAY = re.compile(
    r"明日|あした|明後日|あさって|別の日|来週|[月火水木金土日]曜|\d{1,2}[/月]\d{1,2}"
)
_DAY = re.compile(
    r"(?<!\d)(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)"
    r"|(?P<relative>今日|本日|今朝|昨日|きのう|明日|あした)(?=$|の|に|は|中|[、,）\s])"
)
_REPORT_DAY = re.compile(
    r"(?<!\d)(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)"
    r"|(?P<relative>一昨日|おととい|明後日|あさって|今日|本日|今朝|昨日|きのう|明日|あした)"
)
_SPECIFIC_TASK = re.compile(
    r"予定に(?:ある|入|載)|予定の(?:中の|うちの)|"
    r"(?:この|その|選んだ|選択中の)(?:予定|タスク)|(?:タスク|教材)の残り"
)
_RECORD_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}


@dataclass(frozen=True)
class AdviceContext:
    day: date
    item_id: int | None = None
    records: bool = False


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def greeting_reply(text: str) -> str | None:
    # Match a whole greeting so a request following it is still processed.
    greeting = normalize(text).strip(" 、,。!?~〜")
    greeting = re.sub(r"^マナ(?:さん|ちゃん)?[ 、,。!?~〜]*", "", greeting)
    greeting = re.sub(r"[ 、,。!?~〜]*マナ(?:さん|ちゃん)?$", "", greeting)
    greeting = greeting.strip(" 、,。!?~〜")
    return next(
        (reply for pattern, reply in _GREETINGS if re.fullmatch(pattern, greeting, re.IGNORECASE)),
        None,
    )


def is_prompt_request(text: str) -> bool:
    return bool(_PROMPT_REQUEST.search(text))


def wants_operation(text: str) -> bool:
    return bool(_OPERATION.search(text))


def is_outside(text: str) -> bool:
    return bool(_OUTSIDE.search(text)) or is_prompt_request(text)


def is_advice(text: str) -> bool:
    return bool(
        _DIFFICULTY.search(text) or _STRATEGY.search(text) or _STUDY_METHOD.search(text)
    )


def reports_difficulty(text: str) -> bool:
    return bool(_DIFFICULTY.search(text))


def has_separate_request(text: str) -> bool:
    parts = [
        part.strip() for part in _JOIN.split(text)
        if part.strip(" 、,") and greeting_reply(part) is None
    ]
    if len(parts) > 1 and any(
        not (
            is_advice(part)
            or move_request(part)
            or has_app_context(part)
            or refers_back(part)
        )
        for part in parts
    ):
        return True
    return any(
        not is_advice(part) and other_request(part)
        for part in _REQUEST_TAIL.split(text)[1:]
    )


def has_app_context(text: str) -> bool:
    return bool(_APP_CONTEXT.search(text))


def refers_back(text: str) -> bool:
    return bool(_REFERENCE.search(text))


def wants_record_context(text: str) -> bool:
    return bool(_RECORD.search(text))


def unscheduled_study_method(text: str) -> bool:
    return bool(_STUDY_METHOD.search(text) and not _DIFFICULTY.search(text))


def other_request(text: str) -> bool:
    return bool(_OTHER_REQUEST.search(text)) and not bool(
        re.fullmatch(
            r"(?:(?:何か)?(?:教え|おしえ)て|(?:これ|それ|あれ|どれ)は(?:何)?)\s*[?!。 ]*",
            text,
        )
    )


def is_imperative(text: str) -> bool:
    return bool(_IMPERATIVE.search(text))


def move_request(text: str) -> bool:
    return bool(_MOVE.search(text) and _MOVE_DAY.search(text))


def referenced_day(text: str, today: date) -> date | None:
    match = _DAY.search(text)
    if match is None:
        return None
    return _matched_day(match, today)


def report_day(text: str, today: date) -> date | None:
    """Reject invalid or inconsistent date references in a report."""
    days = {_matched_day(match, today) for match in _REPORT_DAY.finditer(text)}
    if None in days or len(days) > 1:
        raise ValueError("Invalid or conflicting report date")
    return next(iter(days), None)


def _matched_day(match: re.Match, today: date) -> date | None:
    relative = match["relative"]
    if relative in {"一昨日", "おととい"}:
        return today - timedelta(days=2)
    if relative in {"明後日", "あさって"}:
        return today + timedelta(days=2)
    if relative in {"昨日", "きのう"}:
        return today - timedelta(days=1)
    if relative in {"明日", "あした"}:
        return today + timedelta(days=1)
    if relative is not None:
        return today
    try:
        return date(int(match[1] or today.year), int(match[2]), int(match[3]))
    except ValueError:
        return None


def matches_for_text(
    text: str, items: list[PlanItem], targets: dict[int, StudyTarget]
) -> list[PlanItem]:
    normalized = normalize(text).casefold()
    matched = []
    for item in items:
        target = targets.get(item.study_target_id)
        if target is None or item.is_cancelled:
            continue
        label = normalize(format_plan_item_work(item=item, target=target)).casefold()
        title = normalize(target.title).casefold()
        if title and title in normalized:
            matched.append((len(label) if label in normalized else len(title), item))
    best_match = max((length for length, _ in matched), default=0)
    return [item for length, item in matched if length == best_match]


def _task_facts(
    item: PlanItem, target: StudyTarget, result: StudyResult | None
) -> dict[str, str | int]:
    facts: dict[str, str | int] = {
        "予定日": study_date(item).isoformat(),
        "タスク名": target.title[:80],
        "予定時間（分）": item.planned_minutes,
        "実績": _RECORD_LABELS[result.status] if result else "記録なし",
    }
    if item.range_start is not None and item.range_end is not None:
        unit = format_unit_type(target.unit_type) if target.unit_type else ""
        facts["予定範囲"] = f"{item.range_start}〜{item.range_end}{unit}"
    if result and result.actual_end_position is not None:
        facts["最後に終えた位置"] = result.actual_end_position
    if result and result.actual_minutes is not None:
        facts["実際の学習時間（分）"] = result.actual_minutes
    return facts


def resolve_advice(
    text: str,
    *,
    participant_id: str,
    now: datetime,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    results: StudyResultRepository,
    reference: AdviceContext | None,
) -> tuple[AdviceContext, dict[str, str | int]] | str:
    today = to_jst(now).date()
    day_hint = referenced_day(text, today)
    day = day_hint or (reference.day if reference else today)
    records = wants_record_context(text) or bool(reference and reference.records)
    available = [
        item
        for item in items
        if not item.is_cancelled and item.study_target_id in targets
    ]
    day_results = (
        results.list_day_results(participant_id=participant_id, day=day)
        if records
        else []
    )
    if records and day_results:
        existing = {item.id for item in available}
        for result in day_results:
            if (
                result.plan_item_id in existing
                or result.study_target_id not in targets
                or (
                    normalize(targets[result.study_target_id].title).casefold()
                    not in text.casefold()
                    and (reference is None or reference.item_id != result.plan_item_id)
                )
            ):
                continue
            past_item = results.get_plan_item(
                participant_id=participant_id, plan_item_id=result.plan_item_id
            )
            if past_item is not None:
                available.append(past_item)

    on_day = [item for item in available if study_date(item) == day]
    matches = matches_for_text(text, available, targets)
    candidates = [item for item in matches if study_date(item) == day]
    if (
        not candidates
        and matches
        and day_hint is None
        and not records
        and len(matches) == 1
    ):
        candidates = matches
    if not matches and reference and reference.item_id is not None:
        candidates = [item for item in on_day if item.id == reference.item_id]
    if len(candidates) == 1:
        item = candidates[0]
        target = targets[item.study_target_id]
        result = results.get_by_plan_item(
            participant_id=participant_id, plan_item_id=item.id
        )
        if records and result is None:
            return WHICH_RECORD_DAY
        return AdviceContext(study_date(item), item.id, records), _task_facts(
            item, target, result
        )

    if (
        matches
        or len(candidates) > 1
        or _SPECIFIC_TASK.search(text)
        or (reference and reference.item_id is not None)
        or (not has_app_context(text) and reference is None)
    ):
        return WHICH_TASK

    if records:
        if not day_results:
            return WHICH_RECORD_DAY
        counts = Counter(result.status for result in day_results)
        facts = {
            "記録の対象日": day.isoformat(),
            **{label: counts[status] for status, label in _RECORD_LABELS.items()},
        }
        actual_minutes = [
            r.actual_minutes for r in day_results if r.actual_minutes is not None
        ]
        if actual_minutes:
            facts["記録された学習時間（分）"] = sum(actual_minutes)
        return AdviceContext(day, records=True), facts
    if not on_day:
        return "学習計画のどの予定について相談したい？"
    return AdviceContext(day), {
        "予定日": day.isoformat(),
        "予定の件数": len(on_day),
        "予定時間の合計（分）": sum(item.planned_minutes for item in on_day),
    }
