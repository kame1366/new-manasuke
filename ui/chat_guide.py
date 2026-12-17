from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from domain.enums import AttemptStage, PlanningTimeMode
from domain.models import PlanItem, StudyTarget
from domain.time_rules import to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.participant_repository import ParticipantRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatus
from services.remaining_study_service import study_date
from ui.formatters import format_datetime
from ui.navigation import (
    HOME_PAGE,
    PLAN_PAGE,
    RECORDS_PAGE,
    SETTINGS_PAGE,
    SETTINGS_TABS,
)
from ui.readiness import (
    DAILY_TARGET_LABEL,
    SAVE_TIME_MODE_LABEL,
    TIME_MODE_LABELS,
    has_available_time,
)

QUESTION_EXAMPLE = "最初に何をすればいい？"
HELP_COMMAND = "/help"
SELECT_TASK_LABEL = "マナで記録・変更"

_TARGET_SETTINGS = f"「{SETTINGS_PAGE}」→「{SETTINGS_TABS['targets']}」"
_TIME_SETTINGS = f"「{SETTINGS_PAGE}」→「{SETTINGS_TABS['time']}」"
_REGISTER = f"{_TARGET_SETTINGS}で「＋ 学習タスクを新規登録」を開いてね。"
_CREATE = f"「{PLAN_PAGE}」の「学習計画を作成する」を押してね。"
_TODAY = f"「{HOME_PAGE}」の「今日の予定」で確認できるよ。"
_RECORDS = f"上のメニューの「{RECORDS_PAGE}」で確認できるよ。"
_ASK_ERROR = "画面に出ているメッセージをそのまま教えてくれる？"
_NO_TARGET = (
    f"「学習タスクを設定する」から{_TARGET_SETTINGS}を開いて、学習タスクを登録してね。"
)
_NO_MODE = f"「時間設定モードを選ぶ」から{_TIME_SETTINGS}を開き、使う方式を選んで「{SAVE_TIME_MODE_LABEL}」を押してね。"
_NO_AVAILABILITY = f"「学習できる時間を設定する」から{_TIME_SETTINGS}を開き、「毎週の学習時間」か「日付ごとの時間調整」で学習できる時間を登録してね。"
_GOAL_DECISION = "「目標の期限条件を選んでください。」と出たら、期限条件を選んで「この条件で計画生成を続行」を押してね。"


class GuideTopic(StrEnum):
    START = "start"
    TARGET = "target"
    PLAN = "plan"
    PLAN_ERROR = "plan_error"
    TIME = "time"
    POLICY = "policy"
    GOAL = "goal"
    TODAY = "today"
    TODAY_MISSING = "today_missing"
    RECORD = "record"
    RECORD_LOCATION = "record_location"
    PARTIAL = "partial"
    CORRECT = "correct"
    REPLAN = "replan"
    ADJUSTMENT = "adjustment"
    SCHEDULE_EDIT = "schedule_edit"
    UNKNOWN = "unknown"
    INTENT = "intent"


_HELP = re.compile(
    r"どこ|どの画面|どう(?:や|す|し|記録|入力|変更|確認|作|登|送|押|操作|進|使)|"
    r"やり方|方法|使い方|仕方|手順|書き方|使い分け|意味|(?:教え|おしえ)て|"
    r"知りたい|すれば|したら|確認したい|(?:必要|必須|任意)(?:か|なの|ですか)?|なくても|"
    r"ないと|見つから|見当たら|表示されない|出てこない|出ない|でき(?:な|ません)|画面|"
    r"コマンド(?:の|は|って|を|例)|合って(?:る|いますか)|正しい|って何|エラー|失敗"
)
_QUESTION = re.compile(
    r"\?|(?:ですか|ますか|のかな|かな|できるか|いいの|いいんだっけ|よいか|には|場合は|ときは)(?:[。! ]|$)"
)
_UNCERTAIN = re.compile(
    r"でいい|でよい|していい|してもいい|した方が|すべき|つもり|かも|たぶん|だっけ|"
    r"例(?:に|として|:)|(?:と|って)(?:送|入力|打|言)"
)
_REFERENCE = re.compile(
    r"^(?:それ|これ|あれ|さっきの|今の|その(?:操作|ボタン|画面|設定))(?:って|の)?[はが、, ]*"
    r"(?:どこ|どう|どの画面)|^(?:どこ|どの画面|どうやる|もう一度教えて)[?。! ]*$"
)
_QUOTED_COMMAND = re.compile(r"[「『`'\"]\s*/(?:完了|途中まで|未着手|記録の訂正)")
_START = re.compile(
    r"(?:最初|さいしょ|はじめ|初め|初回|まず|登録したばかり|登録したて)"
    r"(?:に|は|の|なら|から|って)?[。、, ]*"
    r"(?:何|なに|どう|どこ|やる(?:べき)?こと|する(?:べき)?こと|すべきこと|手順|ステップ)"
    r"|(?:何|なに|どこ)から(?:始|はじ|手を|進|や|取り組)"
    r"|(?:何|なに)を(?:最初に|まず)(?:す|や)"
    r"|^(?:何|なに)(?:を)?(?:すれば|したら|やれば)(?:いい|良い|よい)(?:の|ですか|でしょうか|かな)?[。!? ]*$",
    re.IGNORECASE,
)
_ONBOARDING = re.compile(
    r"(?:アプリ|Manasuke).{0,12}(?:始め方|使い始め|使い方|どう(?:やって)?使|初めて使|何から始|何をすれば)"
    r"|(?:^|[。!?]\s*)(?:新規|アカウント)?登録した(?:ばかり|て|ところ|けど|のですが|んだけど)"
    r"|(?:^|[。!?]\s*)初めて(?:使|利用|登録)|(?:登録|ログイン)(?:した|できた)?(?:後|あと).{0,12}(?:何|なに|どう|どこ)"
    r"|^(?:使い方|始め方|はじめ方|操作方法|利用方法)(?:を?(?:教えて|おしえて|知りたい)(?:ください|です)?|は)?[。!? ]*$",
    re.IGNORECASE,
)
_RECORD_SUBJECT = re.compile(r"記録|実績|進捗|完了|未着手|終(?:わっ|え)た|途中まで")
_PLAN_SUBJECT = re.compile(r"計画|スケジュール|予定")
_ADJUST_SUBJECT = re.compile(r"残り|反映|承諾|キャンセル|別の日に回|提案|変更案")
_PROBLEM = re.compile(
    r"見つから|見当たら|表示されない|出てこない|出ない|でき(?:な|ません)|エラー|押せない|進めない"
    r"|(?:予定|ボタン)[はが]?ありません"
)


def is_onboarding_request(message: str) -> bool:
    text = unicodedata.normalize("NFKC", message).strip()
    return text.casefold() == HELP_COMMAND or bool(_ONBOARDING.search(text))


def guide_topic(
    message: str,
    *,
    previous: GuideTopic | None,
    pending: GuideTopic | None,
    would_report: bool,
    would_adjust: bool,
) -> GuideTopic | None:
    text = unicodedata.normalize("NFKC", message)
    help_requested = bool(
        _HELP.search(text) or _QUESTION.search(text) or _PROBLEM.search(text)
    )
    if is_onboarding_request(text) or _START.search(text):
        return GuideTopic.START
    if _QUOTED_COMMAND.search(text):
        help_requested = True
    if re.search(
        r"(?:予定|日程).{0,12}(?:変更|移動|ずら|移[すし]).{0,8}(?:方法|やり方|手順|どこ|には)"
        r"|(?:どうやって|どこで|どの画面で).{0,12}(?:予定|日程).{0,8}(?:変更|ずら|移す)",
        text,
    ):
        return GuideTopic.SCHEDULE_EDIT
    if not help_requested:
        if _UNCERTAIN.search(text) and (
            would_report or would_adjust or _RECORD_SUBJECT.search(text)
        ):
            return GuideTopic.INTENT
        return None

    if re.search(r"通常(?:ライン|の回数)|最低ライン|最低限の(?:回数|時間)", text):
        return GuideTopic.POLICY
    if re.search(
        r"時間設定|何時間|学習目安|時間(?:帯)?(?:を|って|は|が|も)?(?:入|設|登録|必要|必須|決|書)|(?:曜日|日付).{0,8}時間",
        text,
    ):
        return GuideTopic.TIME
    if re.search(
        r"達成期限|(?:目標|テスト|締切).{0,14}(?:どこ|登録|設定|入力|期限|必要|必須|任意|ないと|なくても)",
        text,
    ):
        return GuideTopic.GOAL
    if re.search(
        r"(?:教材|問題集|学習タスク|テーマ).{0,16}(?:登録|追加|種類|違い|どこ|選ぶ|入力)"
        r"|(?:登録|追加).{0,10}(?:教材|学習タスク|テーマ)|(?:教材|テーマ)(?:って何|とは)",
        text,
    ) or ("学習タスク" in text and "学習設定" in text):
        return GuideTopic.TARGET
    if _RECORD_SUBJECT.search(text):
        if re.search(r"訂正|修正|直[すしせ]|記録.{0,8}変更", text):
            return GuideTopic.CORRECT
        if re.search(
            r"保存済み|(?:記録|実績).{0,14}(?:見る|見[られ]|確認|どこに出)|過去の記録.{0,6}どこ",
            text,
        ):
            return GuideTopic.RECORD_LOCATION
        if "途中まで" in text or "途中で" in text:
            return GuideTopic.PARTIAL
        if re.search(
            r"記録|実績|進捗|途中まで|未着手|コマンド|/完了|(?:どう|どこ).{0,8}(?:報告|入力)",
            text,
        ):
            return GuideTopic.RECORD
    if _ADJUST_SUBJECT.search(text) and (
        pending == GuideTopic.ADJUSTMENT or re.search(r"調整|予定|提案|反映|承諾", text)
    ):
        return GuideTopic.ADJUSTMENT
    if _PLAN_SUBJECT.search(text) and re.search(
        r"再計画|変更|変え|変する|見直|ずら|組み直", text
    ):
        return GuideTopic.REPLAN
    if re.search(
        r"(?:今日|本日)(?:の|は|って|に)?(?:学習)?(?:やること|すること|学ぶこと|予定|タスク|課題|分|勉強)",
        text,
    ):
        return GuideTopic.TODAY_MISSING if _PROBLEM.search(text) else GuideTopic.TODAY
    if _PLAN_SUBJECT.search(text) and re.search(
        r"学習計画|計画|作成|作[るりれっ]|立て|組[むみ]|生成|ボタン", text
    ):
        return GuideTopic.PLAN_ERROR if _PROBLEM.search(text) else GuideTopic.PLAN
    if re.search(
        r"作(?:成でき|れ)(?:な|ません)|作るボタン|(?:今日|本日).{0,8}(?:出ない|表示されない)",
        text,
    ):
        if "今日" in text or "本日" in text:
            return GuideTopic.TODAY_MISSING
        return GuideTopic.PLAN_ERROR
    if _REFERENCE.search(text):
        return previous or pending or GuideTopic.UNKNOWN
    if re.search(
        r"ボタン.{0,12}(?:見つから|見当たら|出ない|押せな)|使い方|操作方法|操作手順|学習設定|Manasukeの画面",
        text,
    ):
        return previous or pending or GuideTopic.UNKNOWN
    if re.search(r"エラー|表示が出", text):
        return (
            GuideTopic.PLAN_ERROR
            if previous in {GuideTopic.PLAN, GuideTopic.PLAN_ERROR}
            else GuideTopic.UNKNOWN
        )
    if (
        would_report
        or would_adjust
        or (_ADJUST_SUBJECT.search(text) and pending == GuideTopic.ADJUSTMENT)
    ):
        return GuideTopic.INTENT
    return None


def _time_steps(mode: PlanningTimeMode | None) -> str:
    detailed = PlanningTimeMode.DETAILED
    daily = PlanningTimeMode.DAILY_TARGET
    unspecified = PlanningTimeMode.UNSPECIFIED
    if mode == detailed:
        return (
            f"{_TIME_SETTINGS}で「毎週の学習時間」か「日付ごとの時間調整」を使って、学習できる時間を登録してね。\n"
            "毎週の時間帯は「変更を保存」、日付を指定する場合は「＋ 時間を登録」で"
            "「学習できる時間」を選んで「時間を登録」を押すよ。"
        )
    if mode == daily:
        return f"{_TIME_SETTINGS}で「{DAILY_TARGET_LABEL}」を入れて「{SAVE_TIME_MODE_LABEL}」を押してね。"
    if mode == unspecified:
        return f"今の方式は「{TIME_MODE_LABELS[unspecified]}」だよ。方式を保存すれば、学習時間の入力なしで計画を作れるよ。"
    return (
        f"{_TIME_SETTINGS}で「時間設定モード」を選んで「{SAVE_TIME_MODE_LABEL}」を押してね。\n"
        f"- 「{TIME_MODE_LABELS[detailed]}」なら、保存後に毎週の時間帯か日付ごとの追加時間を登録。\n"
        f"- 「{TIME_MODE_LABELS[daily]}」なら、「{DAILY_TARGET_LABEL}」を入力。\n"
        f"- 「{TIME_MODE_LABELS[unspecified]}」なら、時間は入力不要。"
    )


def _has_time(db_path: Path, participant_id: str, now: datetime) -> bool:
    availability = AvailabilityRepository(db_path)
    return has_available_time(
        availability.list_available_times(participant_id),
        availability.list_extra_available_times(participant_id),
        now=now,
    )


def guide_reply(
    topic: GuideTopic,
    *,
    message: str,
    db_path: Path,
    participant_id: str,
    now: datetime,
    status: PlanVersionStatus,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    correction_command: str,
) -> str:
    if topic == GuideTopic.TARGET:
        return (
            f"{_REGISTER}\n"
            "問題集など、ページや問題番号で進めるものは「教材」、英作文練習などは「テーマ」。"
            "「学習タスク名」を入力し、教材なら「学習単位」「開始位置」「終了位置」を指定して"
            "「学習タスクを登録」を押すよ。"
        )
    if topic == GuideTopic.GOAL:
        return (
            f"{_TARGET_SETTINGS}で、対象の「達成期限を設定する」を選ぶとテスト日などを期限にできるよ。"
            "登録済みなら「✏️ 登録済みの学習タスクを編集」を開き、対象を選んで「変更を保存」を押してね。\n"
            "達成期限の設定は任意だよ。"
        )
    if topic == GuideTopic.POLICY:
        return f"現行の画面では「通常・最低ライン」の入力は不要だよ。{_TIME_SETTINGS}で使う方式を選んでね。"
    if topic == GuideTopic.RECORD_LOCATION:
        return _RECORDS
    if topic == GuideTopic.RECORD:
        return (
            f"「{PLAN_PAGE}」の「7日間の予定」で、対象の「{SELECT_TASK_LABEL}」を押してね。\n"
            "チャットを閉じていたら「マナに聞く」で開いて、`/完了` を送って「記録を保存」。"
            "教材名で予定を1件に絞れるなら、"
            "`/完了 数学問題集` のように送るとその場で保存できるよ。\n"
            f"{_RECORDS}"
        )
    if topic == GuideTopic.PARTIAL:
        return (
            "マナのチャットで `/途中まで 数学問題集 15ページまで` のように、教材名と最後に終えた位置を送ってね。\n"
            "一覧が出たら対象を選び、「最後に完了した位置」を確認して「記録を保存」を押すよ。"
            "テーマは位置の代わりに、必要に応じて「実際に取り組んだ時間（分）」を入れてね。"
        )
    if topic == GuideTopic.CORRECT:
        return (
            f"「{RECORDS_PAGE}」で過去の勉強記録を確認できるよ。訂正はチャットで `{correction_command}` を送ってね。\n"
            "「訂正する記録」を選び、「訂正後の結果」を入れて「この内容で記録を訂正する」にチェックし、"
            "「訂正を保存」を押すよ。"
        )
    if topic == GuideTopic.ADJUSTMENT:
        return (
            f"残りの調整案は、このチャットに出るよ。案を確認して「反映する」か「キャンセル」を選んでね。"
            f"反映した予定は「{PLAN_PAGE}」の「7日間の予定」で確認できるよ。"
        )
    if topic == GuideTopic.SCHEDULE_EDIT:
        return (
            f"「{PLAN_PAGE}」の「7日間の予定」で「{SELECT_TASK_LABEL}」を押し、"
            "マナに「この予定を明後日に移して」のように送ってね。"
            "時間が決まっている計画なら「18時に」、学習時間を変えるなら「15分に」も指定できるよ。"
            "変更案の日時を確認して「反映する」を押すと保存されるよ。"
        )
    if topic == GuideTopic.UNKNOWN:
        if re.search(r"エラー|表示が出", message):
            return _ASK_ERROR
        return "いま開いている画面の名前を教えてくれる？"
    if topic == GuideTopic.INTENT:
        return "操作のやり方を知りたい？ それとも今の入力で操作を進めたい？"

    target_exists = any(target.archived_at is None for target in targets.values())
    if topic in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING} and not target_exists:
        return f"今日の予定は「{HOME_PAGE}」に表示されるよ。まず{_REGISTER}"
    if topic in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING} and status.active_plan:
        has_items_today = any(
            not item.is_cancelled
            and item.study_target_id in targets
            and study_date(item) == to_jst(now).date()
            for item in items
        )
        if has_items_today or topic == GuideTopic.TODAY:
            return _TODAY if topic == GuideTopic.TODAY else f"{_TODAY} {_ASK_ERROR}"
        return f"「{PLAN_PAGE}」の「7日間の予定」で今日の日付を確認してね。今の計画では今日の予定が0件だよ。"

    if topic == GuideTopic.START and not target_exists:
        return (
            f"まず{_REGISTER}\n"
            f"登録できたら{_TIME_SETTINGS}で方式を選んで必要な設定を保存。"
            f"そのあと{_CREATE} {_TODAY}"
        )
    if topic == GuideTopic.START and status.active_plan:
        return _TODAY

    settings = ParticipantRepository(db_path).get_time_settings(participant_id)
    mode = settings.mode if settings is not None else None
    if topic == GuideTopic.TIME:
        prefix = f"時間設定の前に、{_REGISTER}\n" if not target_exists else ""
        return prefix + _time_steps(mode)

    attempt = PlanGenerationApplicationService(db_path=db_path).get_active_attempt(
        participant_id=participant_id,
    )
    if attempt is not None and attempt.stage == AttemptStage.AWAITING_GOAL_DECISION:
        return f"上のメニューの「{PLAN_PAGE}」を開いてね。{_GOAL_DECISION}"
    if attempt is not None:
        return f"上のメニューの「{PLAN_PAGE}」で進行中の計画作成を確認してね。"
    if status.active_plan:
        if topic == GuideTopic.REPLAN:
            return (
                f"「{PLAN_PAGE}」で「再計画」を開いてね。"
                "「いつから見直すか」で「今から」か「明日から」を選び、「再計画を実行」を押すよ。\n"
                "教材の未記録の実績を求められたら、先にマナのチャットで記録してね。"
            )
        if topic == GuideTopic.PLAN_ERROR and not re.search(
            r"ボタン|見つから|見当たら", message
        ):
            return f"「{PLAN_PAGE}」で出たメッセージをそのまま教えてくれる？"
        return (
            f"「{PLAN_PAGE}」には「現在の学習計画」が表示されるよ。"
            "作り直す場合は「再計画」から「いつから見直すか」を選んで「再計画を実行」を押してね。"
        )
    if status.next_plan is not None:
        start = format_datetime(status.next_plan.effective_from)
        return (
            f"「{HOME_PAGE}」で、次の学習計画がいつから使えるか確認できるよ。"
            f"適用予定の計画は{start}から有効になり、「今日の予定」に表示されるよ。"
        )

    needs_availability = mode == PlanningTimeMode.DETAILED and not _has_time(
        db_path, participant_id, now
    )
    if topic == GuideTopic.START:
        if mode is None or needs_availability:
            return f"学習タスクは登録済みだよ。{_time_steps(mode)}\n設定できたら{_CREATE} {_TODAY}"
        return f"学習タスクと時間設定は保存済みだよ。{_CREATE} {_TODAY}"

    missing = []
    if not target_exists:
        missing.append(_NO_TARGET)
    if mode is None:
        missing.append(_NO_MODE)
    if needs_availability:
        missing.append(_NO_AVAILABILITY)

    if missing:
        place = _TODAY if topic in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING} else ""
        checks = "\n".join(f"- {step}" for step in missing)
        return (
            f"{place} 上のメニューの「{PLAN_PAGE}」を開いて、次の設定を確認してね。\n"
            f"{checks}\n\n設定がそろうと「学習計画を作成する」が表示されるよ。"
        ).strip()
    if topic == GuideTopic.PLAN_ERROR:
        return f"「{PLAN_PAGE}」の「学習計画を作成する」が入口だよ。{_ASK_ERROR}"
    if topic in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING}:
        return f"{_TODAY} まだ有効な計画がなければ、{_CREATE}"
    return f"上のメニューの「{PLAN_PAGE}」を開き、「学習計画を作成する」を押してね。"
