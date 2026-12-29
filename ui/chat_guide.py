from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from ui.content_drafts import ContentDraft, OPEN_ADD_CONTENT, addition_instructions
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from ai.errors import (
    AIConfigurationError,
    AIGenerationError,
    AIOutputInvalidError,
    AIRequestTimeoutError,
    PlanningDataChangedError,
)
from domain.enums import AttemptStage, PlanningTimeMode, StudyTargetKind
from domain.models import PlanItem, StudyTarget
from planning.attempt_errors import (
    AttemptAlreadyRunningError,
    DeadlineSelectionInfeasibleError,
)
from planning.study_result_errors import (
    MaterialUnrecordedBlockError,
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
)
from repositories.availability_repository import AvailabilityRepository
from repositories.participant_repository import ParticipantRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatus
from ui.formatters import format_datetime
from ui.messages import user_message_for_exception
from ui.navigation import (
    CONTENTS_PAGE,
    HOME_PAGE,
    PAUSED_CONTENTS_LABEL,
    PLAN_PAGE,
    RECORDS_PAGE,
)
from ui.readiness import (
    TIME_MODE_LABELS,
    WEEKDAY_TARGET_LABEL,
    WEEKEND_TARGET_LABEL,
    WEEKLY_TIME_LABEL,
    has_available_time,
    missing_plan_setup,
    visible_attempt,
    visible_today_items,
)

QUESTION_EXAMPLE = "最初に何をすればいい？"
HELP_COMMAND = "/help"
SELECT_TASK_LABEL = "マナで記録・変更"
SELECT_GROUP_LABEL = "マナでまとめて記録"

_TARGET_SETTINGS = f"「{CONTENTS_PAGE}」"
_TIME_SETTINGS = f"「{PLAN_PAGE}」の「勉強できる時間」"
_REGISTER = f"{_TARGET_SETTINGS}で「追加」か「学習内容を追加」を押してね。"
_CREATE = f"「{PLAN_PAGE}」で「計画を作成する」を押してね。"
_TODAY = f"「{HOME_PAGE}」の「今日の予定」で確認してね。"
_RECORDS = f"「{RECORDS_PAGE}」で勉強した結果を確認できるよ。"
_ASK_ERROR = "画面に出ているメッセージをそのまま教えてね。"
_NO_MODE = f"{_TIME_SETTINGS}で「時間設定方法を選ぶ」を押してね。"
_NO_AVAILABILITY = f"{_TIME_SETTINGS}の「変更」を開いて、普段か特定の日に勉強できる時間帯を追加してね。"
_GOAL_DECISION = "それぞれの期限をどう扱うか選んで「計画作成を続ける」を押そう。"


class GuideTopic(StrEnum):
    START = "start"
    INDEX = "index"
    MANA = "mana"
    MANA_COMMANDS = "mana_commands"
    MANA_ADVICE = "mana_advice"
    MANA_REFLECTION = "mana_reflection"
    MANA_REMAINDER = "mana_remainder"
    ARCHIVE = "archive"
    COMPLETE = "complete"
    NOT_DONE = "not_done"
    REASON = "reason"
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


# These IDs are also used by chat buttons. Labels never become executable input.
TOPIC_LABELS = {
    GuideTopic.MANA: "マナの使い方",
    GuideTopic.MANA_COMMANDS: "コマンドの使い方",
    GuideTopic.MANA_ADVICE: "学習相談",
    GuideTopic.MANA_REFLECTION: "振り返り",
    GuideTopic.MANA_REMAINDER: "残りの調整",
    GuideTopic.START: "はじめ方",
    GuideTopic.TARGET: "学習内容",
    GuideTopic.TIME: "時間設定",
    GuideTopic.PLAN: "計画",
    GuideTopic.TODAY: "今日の予定",
    GuideTopic.RECORD: "記録",
    GuideTopic.COMPLETE: "/完了 の使い方",
    GuideTopic.PARTIAL: "/途中まで の使い方",
    GuideTopic.NOT_DONE: "/未着手 の使い方",
    GuideTopic.CORRECT: "訂正",
    GuideTopic.SCHEDULE_EDIT: "予定変更",
    GuideTopic.REPLAN: "計画を作り直す",
    GuideTopic.ARCHIVE: "学習の休止・再開",
    GuideTopic.REASON: "計画の理由",
    GuideTopic.UNKNOWN: "エラー",
    GuideTopic.INDEX: "使い方一覧",
}

GUIDE_BUTTON_LABELS = TOPIC_LABELS | {
    GuideTopic.START: "最初の手順",
    GuideTopic.TARGET: "学習内容を追加",
    GuideTopic.TIME: "時間を設定",
    GuideTopic.PLAN: "計画を作る",
    GuideTopic.TODAY: "今日の予定",
    GuideTopic.RECORD: "勉強を記録",
    GuideTopic.COMPLETE: "全部できたとき",
    GuideTopic.PARTIAL: "途中までできたとき",
    GuideTopic.NOT_DONE: "取り組めなかったとき",
    GuideTopic.CORRECT: "記録を直す",
    GuideTopic.SCHEDULE_EDIT: "予定を変える",
    GuideTopic.REPLAN: "計画を見直す",
    GuideTopic.REASON: "計画の理由",
    GuideTopic.UNKNOWN: "エラーが出た",
}

GUIDE_MENU_GROUPS = (
    (None, (GuideTopic.MANA,)),
    (
        "使い始める",
        (
            GuideTopic.START,
            GuideTopic.TARGET,
            GuideTopic.TIME,
            GuideTopic.PLAN,
        ),
    ),
    (
        "日々の勉強",
        (
            GuideTopic.TODAY,
            GuideTopic.RECORD,
            GuideTopic.CORRECT,
            GuideTopic.SCHEDULE_EDIT,
        ),
    ),
    (
        "計画の見直し・困ったとき",
        (
            GuideTopic.REPLAN,
            GuideTopic.ARCHIVE,
            GuideTopic.REASON,
            GuideTopic.UNKNOWN,
        ),
    ),
)

MANA_MENU_GROUPS = (
    ("入力のしかた", (GuideTopic.MANA_COMMANDS,)),
    (
        "記録・予定",
        (
            GuideTopic.RECORD,
            GuideTopic.CORRECT,
            GuideTopic.SCHEDULE_EDIT,
            GuideTopic.MANA_REMAINDER,
        ),
    ),
    (
        "相談・振り返り",
        (
            GuideTopic.MANA_ADVICE,
            GuideTopic.MANA_REFLECTION,
            GuideTopic.REASON,
        ),
    ),
    (None, (GuideTopic.INDEX,)),
)


_TOPIC_ALIASES = {label: topic for topic, label in TOPIC_LABELS.items()} | {
    "学習計画": GuideTopic.PLAN,
    "学習タスク": GuideTopic.TARGET,
    "再計画": GuideTopic.REPLAN,
    "アーカイブ・復元": GuideTopic.ARCHIVE,
    "計画の対象を変更": GuideTopic.ARCHIVE,
    "休止": GuideTopic.ARCHIVE,
    "再開": GuideTopic.ARCHIVE,
    "勉強できる時間": GuideTopic.TIME,
    "学習できる時間": GuideTopic.TIME,
    "時間設定モード": GuideTopic.TIME,
    "アーカイブ": GuideTopic.ARCHIVE,
    "復元": GuideTopic.ARCHIVE,
    "/完了": GuideTopic.COMPLETE,
    "完了": GuideTopic.COMPLETE,
    "/途中まで": GuideTopic.PARTIAL,
    "途中まで": GuideTopic.PARTIAL,
    "/未着手": GuideTopic.NOT_DONE,
    "未着手": GuideTopic.NOT_DONE,
    "/記録の訂正": GuideTopic.CORRECT,
    "/記録の修正": GuideTopic.CORRECT,
    "記録の修正": GuideTopic.CORRECT,
    "記録の訂正": GuideTopic.CORRECT,
    "マナ": GuideTopic.MANA,
    "マナに聞く": GuideTopic.MANA,
    "チャット": GuideTopic.MANA,
    "チャットの使い方": GuideTopic.MANA,
    "マナにできること": GuideTopic.MANA,
    "コマンド": GuideTopic.MANA_COMMANDS,
    "相談": GuideTopic.MANA_ADVICE,
    "AI相談": GuideTopic.MANA_ADVICE,
    "振り返りの使い方": GuideTopic.MANA_REFLECTION,
    "残りの調整方法": GuideTopic.MANA_REMAINDER,
    "予定の変更": GuideTopic.SCHEDULE_EDIT,
    "始め方": GuideTopic.START,
    "達成期限": GuideTopic.GOAL,
    "目標": GuideTopic.GOAL,
}


@dataclass(frozen=True)
class GuideLink:
    page: str
    label: str
    section: str | None = None
    content_drafts: tuple[ContentDraft, ...] = ()


@dataclass(frozen=True)
class GuideReply:
    text: str
    link: GuideLink | None = None
    topics: tuple[GuideTopic, ...] = (GuideTopic.INDEX,)
    draft_command: str | None = None


_TARGET_LINK = GuideLink(CONTENTS_PAGE, "学習内容を開く", "targets")
_ADD_LINK = GuideLink(CONTENTS_PAGE, OPEN_ADD_CONTENT, "targets", (ContentDraft(),))
_TIME_LINK = GuideLink(PLAN_PAGE, "勉強できる時間を開く", "time")
_ARCHIVE_LINK = GuideLink(CONTENTS_PAGE, f"{PAUSED_CONTENTS_LABEL}の一覧を開く", "archive")
_PLAN_LINK = GuideLink(PLAN_PAGE, "学習計画を開く")
_HOME_LINK = GuideLink(HOME_PAGE, "ホームを開く")
_RECORDS_LINK = GuideLink(RECORDS_PAGE, "過去の記録を開く")

_INDEX_TOPICS = tuple(topic for _, topics in GUIDE_MENU_GROUPS for topic in topics)
_MANA_TOPICS = tuple(topic for _, topics in MANA_MENU_GROUPS for topic in topics)
_RECORD_TOPICS = (
    GuideTopic.COMPLETE,
    GuideTopic.CORRECT,
    GuideTopic.INDEX,
)


def help_command_topic(message: str) -> GuideTopic | None:
    text = unicodedata.normalize("NFKC", message).strip()
    parts = text.split(maxsplit=1)
    if not parts or parts[0].casefold() != HELP_COMMAND:
        return None
    if len(parts) == 1:
        return GuideTopic.START
    return _TOPIC_ALIASES.get(parts[1].strip(" ?!。"), GuideTopic.UNKNOWN)


# Reuse the actual user-facing messages to recognize pasted errors.
_ERROR_TOPICS = {
    MaterialUnrecordedBlockError: GuideTopic.REPLAN,
    AttemptAlreadyRunningError: GuideTopic.PLAN_ERROR,
    DeadlineSelectionInfeasibleError: GuideTopic.GOAL,
    StudyResultAlreadyExistsError: GuideTopic.CORRECT,
    StudyResultCorrectionLockedError: GuideTopic.CORRECT,
    AIConfigurationError: GuideTopic.PLAN_ERROR,
    AIRequestTimeoutError: GuideTopic.PLAN_ERROR,
    AIOutputInvalidError: GuideTopic.PLAN_ERROR,
    AIGenerationError: GuideTopic.PLAN_ERROR,
    PlanningDataChangedError: GuideTopic.PLAN_ERROR,
}


def _reported_error(message: str) -> type[Exception] | None:
    return next(
        (
            error
            for error in _ERROR_TOPICS
            if user_message_for_exception(error()).split("。", 1)[0] in message
        ),
        None,
    )


_HELP = re.compile(
    r"どこ|どの画面|どう(?:や|す|し|記録|入力|変更|確認|作|登|送|押|操作|進|使)|"
    r"やり方|方法|使い方|仕方|手順|書き方|使い分け|意味|(?:教え|おしえ)て|"
    r"知りたい|分からな|わからな|分かりません|すれば|したら|確認したい|(?:必要|必須|任意)(?:か|なの|ですか)?|なくても|"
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
_MANA_OVERVIEW = re.compile(
    r"(?:マナ(?:に聞く|さん|ちゃん)?|チャット)(?:の|って|は|を)?"
    r"(?:使い方|操作方法|できること|どう(?:やって)?使[うえ]|使いこなす)"
    r"|マナ(?:には|に|は|って|で)(?:何|なに)(?:を|が|まで)?(?:頼め|聞け|でき|相談でき|聞けば|頼めば)"
    r"|マナ(?:に|は)(?:どんなこと|どんな質問)(?:を|が)?(?:頼め|聞け|相談でき)"
    r"|(?:マナに聞く|マナのチャット)(?:ボタン)?(?:は|が)?(?:どこ|見つから|見当たら|開き方)"
    r"|マナの開き方"
)
_MANA_ADVICE_HELP = re.compile(
    r"(?:学習相談|AI相談|勉強の相談)(?:の|は|って)?(?:使い方|やり方|方法|仕方|どう|について)"
    r"|マナ(?:に|で)(?:どう(?:やって)?相談|相談する(?:方法|には)|何を相談でき)"
    r"|マナの相談(?:機能)?の使い方",
    re.IGNORECASE,
)
_MANA_REFLECTION_HELP = re.compile(
    r"マナ(?:で|の).{0,8}振り返り(?:機能)?(?:の|は|って)?(?:使い方|やり方|方法|仕方|どう)"
    r"|(?:^振り返り|振り返り機能)(?:の|は|って)?(?:使い方|やり方|方法|仕方|どう)"
    r"|マナで振り返る(?:方法|には)|振り返り機能(?:って何|とは)"
)
_MANA_REMAINDER_HELP = re.compile(
    r"残り(?:の予定|の勉強)?(?:を|の)?(?:調整|回す).{0,5}(?:方法|やり方|仕方|手順|使い方)"
    r"|残りを調整する(?:って何|とは|の意味)"
)
_MANA_COMMANDS_HELP = re.compile(
    r"(?:マナの)?コマンド(?:の|は|って)?(?:使い方|やり方|入力方法|一覧|種類|どう|何)"
    r"|(?:どんな|どの|何の)コマンド(?:が|を)?(?:使え|使う|ある)"
)

_RECORD_SUBJECT = re.compile(r"記録|実績|進捗|完了|未着手|終(?:わっ|え)た|途中まで")
_PLAN_SUBJECT = re.compile(r"計画|スケジュール|予定")
_ADJUST_SUBJECT = re.compile(r"残り|反映|承諾|キャンセル|別の日に回|提案|変更案")
_PROBLEM = re.compile(
    r"見つから|見当たら|表示されない|出てこない|出ない|でき(?:な|ません)|エラー|押せない|進めない"
    r"|(?:予定|ボタン)[はが]?(?:ありません|ない)"
)


def is_onboarding_request(message: str) -> bool:
    text = unicodedata.normalize("NFKC", message).strip()
    return text.casefold() == HELP_COMMAND or bool(_ONBOARDING.search(text))


def is_guide_reference(message: str) -> bool:
    return bool(_REFERENCE.search(unicodedata.normalize("NFKC", message)))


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
    if (command_topic := help_command_topic(text)) is not None:
        return command_topic
    short = text.strip(" ?!。")
    if short == "使い方一覧" or (previous is not None and short == "戻る"):
        return GuideTopic.INDEX
    # Bare report words and correction requests remain executable input.
    if (
        previous is not None
        and short in _TOPIC_ALIASES
        and not short.startswith("/")
        and short not in {"完了", "途中まで", "未着手", "記録の訂正"}
    ):
        return _TOPIC_ALIASES[short]
    if short in {"マナの使い方", "チャットの使い方", "マナにできること"}:
        return GuideTopic.MANA
    if _MANA_ADVICE_HELP.search(text):
        return GuideTopic.MANA_ADVICE
    if _MANA_REFLECTION_HELP.search(text):
        return GuideTopic.MANA_REFLECTION
    if _MANA_REMAINDER_HELP.search(text):
        return GuideTopic.MANA_REMAINDER
    if _MANA_COMMANDS_HELP.search(text) and not re.search(
        r"/(?:完了|途中まで|未着手|記録の訂正)", text
    ):
        return GuideTopic.MANA_COMMANDS
    if _MANA_OVERVIEW.search(text):
        return GuideTopic.MANA
    if (error := _reported_error(text)) is not None:
        return _ERROR_TOPICS[error]
    if re.search(
        r"(?:なぜ|どうして|なんで).{0,12}(?:この日|その日).{0,12}(?:勉強|学習)", text
    ):
        return GuideTopic.REASON
    if re.search(
        r"アーカイブ|復元|計画から外|計画(?:の対象)?に戻"
        r"|(?:学習内容|教材|タスク|休止中).{0,16}(?:休止|再開)|(?:学習|勉強)を(?:休止|再開)",
        text,
    ) and (
        help_requested or re.search(r"したい|戻したい|戻す|した教材|(?:休止|再開)する", text)
    ):
        return GuideTopic.ARCHIVE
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
    if re.search(r"再計画|計画を作り直", text) and (
        help_requested or "いつ反映" in text or "できない" in text
    ):
        return GuideTopic.REPLAN
    if re.search(r"計画.{0,12}(?:いつ|何時|何日).{0,12}(?:反映|適用)", text) or (
        previous in {GuideTopic.PLAN, GuideTopic.PLAN_ERROR, GuideTopic.REPLAN}
        and re.search(r"いつ.{0,6}(?:反映|適用)", text)
    ):
        return GuideTopic.REPLAN
    if re.search(r"今日の予定.{0,12}(?:ない|見えない|空|ゼロ|0件)", text):
        return GuideTopic.TODAY_MISSING
    if re.search(r"計画.{0,12}ボタン.{0,8}ない", text):
        return GuideTopic.PLAN_ERROR
    if re.search(r"(?:教材|問題集|学習内容|学習タスク|テーマ).{0,12}(?:登録|追加)したい", text):
        return GuideTopic.TARGET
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
        r"期限|(?:目標|テスト|締切).{0,14}(?:どこ|登録|設定|入力|期限|必要|必須|任意|ないと|なくても)",
        text,
    ):
        return GuideTopic.GOAL
    if re.search(
        r"(?:教材|問題集|学習内容|学習タスク|テーマ).{0,16}(?:登録|追加|種類|違い|どこ|選ぶ|入力)"
        r"|(?:登録|追加).{0,10}(?:教材|学習内容|学習タスク|テーマ)|(?:教材|テーマ)(?:って何|とは)",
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
        if "/完了" in text:
            return GuideTopic.COMPLETE
        if "/未着手" in text:
            return GuideTopic.NOT_DONE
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
    if is_guide_reference(text):
        return previous or pending or GuideTopic.UNKNOWN
    if re.search(
        r"ボタン.{0,12}(?:見つから|見当たら|出ない|押せな|ない)|使い方|操作方法|操作手順|学習設定|Manasukeの画面",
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
    save = "保存だけなら「設定だけ保存する」、反映するなら「保存して計画を作り直す」を選んでね。計画がまだないときは「変更を保存」で進めるよ。"
    if mode == PlanningTimeMode.DETAILED:
        return (
            f"{_TIME_SETTINGS}の「変更」を開いてね。\n\n"
            f"曜日ごとの設定は「{WEEKLY_TIME_LABEL}」、日付を指定するなら「その日だけの変更」で入力してね。\n\n{save}"
        )
    if mode == PlanningTimeMode.DAILY_TARGET:
        return f"{_TIME_SETTINGS}の「変更」で「{WEEKDAY_TARGET_LABEL}」と「{WEEKEND_TARGET_LABEL}」を入力してね。\n\n{save}"
    if mode == PlanningTimeMode.UNSPECIFIED:
        return f"「{TIME_MODE_LABELS[mode]}」が選ばれているよ。勉強時間を決めたいときは{_TIME_SETTINGS}の「変更」を開いてね。"
    options = "\n".join(f"- {label}" for label in TIME_MODE_LABELS.values())
    return f"{_NO_MODE}\n\n{options}"


def _has_time(db_path: Path, participant_id: str, now: datetime) -> bool:
    availability = AvailabilityRepository(db_path)
    return has_available_time(
        availability.list_available_times(participant_id),
        availability.list_extra_available_times(participant_id),
        now=now,
    )


def _record_guide(
    topic: GuideTopic,
    *,
    status: PlanVersionStatus | None,
    targets: dict[int, StudyTarget],
) -> GuideReply:
    before_plan = (
        "計画が始まったら、勉強した結果を記録できるよ。\n\n"
        if status is not None and status.active_plan is None else ""
    )

    if topic == GuideTopic.RECORD:
        return GuideReply(
            before_plan
            + "「数学ワーク」は例だよ。自分の勉強の名前に変えて送ってね。\n\n"
            "- 予定を全部終えたら `/完了 数学ワーク`\n"
            "- 途中までできたら `/完了 数学ワーク 15ページまで`\n\n"
            "予定が一つに決まり、必要な入力がそろうと、その場で保存されるよ。"
            "入力する画面が出たら、内容を確認して「記録を保存」を押してね。"
            f"\n\n「{PLAN_PAGE}」で「{SELECT_TASK_LABEL}」を押して、予定を先に選ぶこともできるよ。",
            _PLAN_LINK,
            _RECORD_TOPICS,
        )

    examples = {
        GuideTopic.COMPLETE: (
            "予定どおり最後まで終わったときに使うよ。",
            "/完了 数学ワーク",
            "/完了",
        ),
        GuideTopic.PARTIAL: (
            "最後に終えたページや問題の番号を教えてね。",
            "/完了 数学ワーク 15ページまで",
            "/完了",
        ),
    }
    if topic == GuideTopic.NOT_DONE:
        return GuideReply("取り組んでいない予定は、記録なしのまま計画を作り直せるよ。",
                          _PLAN_LINK, (GuideTopic.REPLAN, GuideTopic.INDEX))
    description, example, command = examples[topic]
    theme_note = (
        "\n\n時間を聞かれたら、実際に勉強した時間を分で入れてね。"
        if status is None
        or any(t.kind == StudyTargetKind.THEME for t in targets.values())
        else ""
    )
    return GuideReply(
        f"{before_plan}{description}\n\n例 `{example}`\n"
        "「数学ワーク」は自分の勉強の名前に変えて送ってね。"
        "\n\n予定が一つに決まり、必要な入力がそろうと、その場で保存されるよ。"
        f"入力する画面が出たら、内容を確認して「記録を保存」を押してね。{theme_note}",
        topics=(GuideTopic.RECORD, GuideTopic.INDEX),
        draft_command=command,
    )


def guide_reply(
    topic: GuideTopic,
    *,
    message: str,
    db_path: Path,
    participant_id: str,
    now: datetime,
    status: PlanVersionStatus | None,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    correction_command: str,
    command_details: Mapping[str, str],
) -> GuideReply:
    error = _reported_error(message)
    if error == AIConfigurationError:
        return GuideReply(
            "計画を作るためのAIの設定に問題があるよ。画面のメッセージを開発者に伝えてね。",
            _PLAN_LINK,
        )
    if error in {
        AIRequestTimeoutError,
        AIOutputInvalidError,
        AIGenerationError,
        PlanningDataChangedError,
    }:
        return GuideReply(user_message_for_exception(error()), _PLAN_LINK)
    if error == StudyResultCorrectionLockedError:
        return GuideReply(
            "この教材は、後の予定にも勉強の記録があるため、今はこの記録を直せないよ。",
            _RECORDS_LINK,
        )
    if error == DeadlineSelectionInfeasibleError:
        return GuideReply(
            f"指定した期限までに終える計画を作れなかったよ。{_TARGET_SETTINGS}で期限や勉強する範囲を見直してね。",
            _TARGET_LINK,
        )
    if topic == GuideTopic.INDEX:
        return GuideReply("どの使い方を知りたい？", topics=_INDEX_TOPICS)
    if topic == GuideTopic.MANA:
        return GuideReply(
            "画面右下の「マナに聞く」を押すと、マナが開くよ。"
            f"下の入力欄に「{QUESTION_EXAMPLE}」のように書いて、右の矢印を押すとメッセージを送れるよ。",
            topics=_MANA_TOPICS,
        )
    if topic == GuideTopic.MANA_COMMANDS:
        commands = "\n".join(
            f"- `{command}`　{description}"
            for command, description in command_details.items()
        )
        return GuideReply(
            "入力欄のすぐ上にある「コマンド」を押してね。入力欄に `/` と打っても候補が出るよ。"
            "使いたいものを選ぶと、入力欄に入るよ。\n\n"
            f"{commands}\n\n"
            "勉強を記録するときは、`/完了 数学ワーク` のように、自分の勉強の名前を足して送ってね。"
            "予定が一つに決まり、必要な入力がそろうと、その場で保存されるよ。",
            topics=(
                GuideTopic.RECORD,
                GuideTopic.CORRECT,
                GuideTopic.MANA,
                GuideTopic.INDEX,
            ),
        )
    if topic == GuideTopic.MANA_ADVICE:
        return GuideReply(
            "何から始めるか、どう進めるか迷ったら、マナに聞いてね。"
            "いつの、どの勉強かを書くと、予定や記録を見ながら相談できるよ。"
            "\n\n**相談の例**\n"
            "- 今日の予定の数学ワーク、疲れて全部できそうにない\n"
            "- 今日の実績を振り返って、次にどう活かせばいい？\n\n"
            "AIに相談できる回数には上限があるよ。",
            topics=(GuideTopic.TODAY, GuideTopic.MANA, GuideTopic.INDEX),
        )
    if topic == GuideTopic.MANA_REFLECTION:
        return GuideReply(
            "1. ホームの「今日を振り返る」か、マナの「今日の振り返り」を押す。"
            "「振り返る」と送っても始められるよ。\n"
            "2. マナの質問に、気づいたことをひとこと返す。例「先に例題を見たら解きやすかった」\n"
            "3. 終わりたいときは「終了する」を押す。質問に答える前でも終われるよ。"
            "「もう少し振り返る」が出たら、続けられるよ。\n\n"
            "「今日はここまで」と送ったあとなどに案内が出ることもあるよ。"
            "見送るなら「今は振り返らない」を押してね。\n\n"
            "工夫を残すなら「勉強の工夫を覚える」で「保存する」を選んでね。"
            "保存した工夫は「過去の記録」で見たり、直したり、消したりできるよ。",
            topics=(GuideTopic.MANA_ADVICE, GuideTopic.MANA, GuideTopic.INDEX),
        )
    if topic == GuideTopic.MANA_REMAINDER:
        return GuideReply(
            "1. 途中までできたと記録したあと、「残りを調整する」が出たら押す。\n"
            "2. 「今日もう少し進める」や「別の日に回す」などから選ぶ。日付を聞かれたら「明日」のように送る。\n"
            "3. 新しい予定が出たら、内容を見て「反映する」を押す。やめるなら「キャンセル」を押す。",
            topics=(
                GuideTopic.RECORD,
                GuideTopic.SCHEDULE_EDIT,
                GuideTopic.MANA,
                GuideTopic.INDEX,
            ),
        )
    if topic == GuideTopic.TARGET:
        return GuideReply(addition_instructions(), _ADD_LINK, (GuideTopic.TIME, GuideTopic.INDEX))
    if topic == GuideTopic.GOAL:
        return GuideReply(
            f"{_TARGET_SETTINGS}で、期限を変えたい学習内容の「編集」を押してね。「いつまでに終わらせたいですか？」で選べるよ。"
            "期限を外すには日付欄を空にして保存しよう。",
            _TARGET_LINK,
        )
    if topic == GuideTopic.POLICY:
        return GuideReply(
            f"通常・最低の回数は入力不要だよ。1日の勉強時間を決めたいときは{_TIME_SETTINGS}を開いてね。",
            _TIME_LINK, (GuideTopic.TIME, GuideTopic.INDEX),
        )
    if topic == GuideTopic.ARCHIVE:
        if re.search(r"戻[しす]|復元|(?<!・)再開", message):
            return GuideReply(
                f"{_TARGET_SETTINGS}の「{PAUSED_CONTENTS_LABEL}」で学習内容の「再開」を押してね。"
                "休止中の目標は計画に含まれないよ。",
                _ARCHIVE_LINK,
            )
        return GuideReply(
            f"{_TARGET_SETTINGS}で、休みたい学習内容の「休止」を押してね。関連する目標も休止するよ。勉強の記録は残るよ。"
            f"再開するときは「{PAUSED_CONTENTS_LABEL}」を開こう。",
            _TARGET_LINK,
        )
    if topic == GuideTopic.RECORD_LOCATION:
        return GuideReply(
            _RECORDS, _RECORDS_LINK, (GuideTopic.CORRECT, GuideTopic.INDEX)
        )
    if topic in {
        GuideTopic.RECORD,
        GuideTopic.COMPLETE,
        GuideTopic.PARTIAL,
        GuideTopic.NOT_DONE,
    }:
        return _record_guide(topic, status=status, targets=targets)
    if topic == GuideTopic.CORRECT:
        prefix = (
            "この予定には、すでに記録があるよ。\n\n"
            if error == StudyResultAlreadyExistsError
            else ""
        )
        return GuideReply(
            prefix + f"1. マナに `{correction_command}` と送る。\n"
            "2. 直したい記録を選び、正しい結果を入れる。\n"
            "3. 「この内容で記録を訂正する」にチェックを入れ、「訂正を保存」を押す。\n\n"
            "同じ教材で後の予定も記録していると、前の記録を直せないことがあるよ。",
            _RECORDS_LINK,
            draft_command=correction_command,
        )
    if topic == GuideTopic.ADJUSTMENT:
        return GuideReply(
            "このチャットに出ている変更案を確認してね。"
            "\n\n- その案でよければ「反映する」。\n- 取りやめるなら「キャンセル」。"
            f"\n\n変更後の予定は「{PLAN_PAGE}」の「7日間の予定」で見られるよ。",
            _PLAN_LINK,
        )
    if topic == GuideTopic.SCHEDULE_EDIT:
        timing = (
            "\n\n勉強を始める時刻は「この予定を18時に移して」、勉強する長さは「この予定を15分にして」と送れるよ。"
            if status
            and status.active_plan
            and status.active_plan.time_mode == PlanningTimeMode.DETAILED
            else ""
        )
        return GuideReply(
            f"1. 「{PLAN_PAGE}」の「7日間の予定」で「{SELECT_TASK_LABEL}」を押す。\n"
            "2. マナに「この予定を明日に移して」のように送る。\n"
            f"3. 新しい予定が出たら、内容を見て「反映する」を押す。{timing}",
            _PLAN_LINK,
        )
    if topic == GuideTopic.REASON:
        return GuideReply(
            "どうしてこの予定になったか知りたいときは、どの日の、どの勉強か教えてね。"
            "\n\n例「なぜ明日に数学ワークをやるの？」",
            _PLAN_LINK,
        )
    if topic == GuideTopic.UNKNOWN:
        if re.search(r"エラー|表示が出", message):
            return GuideReply(_ASK_ERROR)
        if help_command_topic(message) is not None:
            return GuideReply(
                "どの使い方か分からなかったよ。下から選んでね。"
                "\n\n`/help 時間設定` のように聞くこともできるよ。",
                topics=_INDEX_TOPICS,
            )
        return GuideReply("どの画面で迷っている？ 画面の名前を教えてね。")
    if topic == GuideTopic.INTENT:
        return GuideReply("使い方を知りたい？ それとも、今の内容で記録や変更をしたい？")

    if topic == GuideTopic.TIME:
        settings = ParticipantRepository(db_path).get_time_settings(participant_id)
        return GuideReply(_time_steps(settings.mode if settings else None), _TIME_LINK)

    if status is None:
        return GuideReply(
            f"計画の状態を読み込めなかったよ。「{PLAN_PAGE}」を開いて確認してね。",
            _PLAN_LINK,
        )
    attempt = None
    if topic not in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING} or not (
        status.active_plan or status.next_plan
    ):
        attempt = visible_attempt(
            PlanGenerationApplicationService(db_path=db_path).get_active_attempt(
                participant_id=participant_id
            ),
            now=now,
        )
    if attempt is not None:
        if attempt.stage == AttemptStage.AWAITING_GOAL_DECISION:
            return GuideReply(
                f"計画作成が、期限についての選択を待っているよ。\n\n「{PLAN_PAGE}」を開こう。{_GOAL_DECISION}",
                _PLAN_LINK,
            )
        return GuideReply(
            f"計画を作成中だよ。「{PLAN_PAGE}」で今の進み具合を確認してね。",
            _PLAN_LINK,
        )

    target_exists = any(target.archived_at is None for target in targets.values())
    if topic == GuideTopic.START and not target_exists and targets:
        return GuideReply(
            f"今は計画に入れられる学習内容がないよ。新しく追加するか、休止中の学習を再開しよう。\n\n{_REGISTER}",
            _TARGET_LINK,
            (GuideTopic.ARCHIVE, GuideTopic.INDEX),
        )
    if (
        topic in {GuideTopic.START, GuideTopic.TODAY, GuideTopic.TODAY_MISSING}
        and status.active_plan
    ):
        today_items = visible_today_items(items, targets.values(), now=now)
        if today_items:
            text = f"今日の予定は{len(today_items)}件あるよ。{_TODAY}"
            if topic == GuideTopic.TODAY_MISSING:
                text += f"\n\n見当たらなければ、{_ASK_ERROR}"
            return GuideReply(text, _HOME_LINK, (GuideTopic.RECORD, GuideTopic.INDEX))
        next_step = f"「{PLAN_PAGE}」の「7日間の予定」で、ほかの日の勉強を確認してね。"
        if status.next_plan:
            next_step = (
                f"次の計画は{format_datetime(status.next_plan.effective_from)}から始まるよ。\n\n"
                + next_step
            )
        return GuideReply(
            f"今の計画では、今日の勉強の予定はないよ。\n\n{next_step}", _PLAN_LINK
        )
    if (
        topic in {GuideTopic.START, GuideTopic.TODAY, GuideTopic.TODAY_MISSING}
        and status.next_plan
    ):
        start = format_datetime(status.next_plan.effective_from)
        return GuideReply(
            f"計画はできているよ。{start}から使えるようになるから、その時刻になったら「{HOME_PAGE}」で確認してね。",
            _HOME_LINK,
            (GuideTopic.PLAN, GuideTopic.INDEX),
        )

    if status.active_plan or status.next_plan:
        if (
            topic == GuideTopic.REPLAN
            and status.next_plan
            and re.search(
                r"(?:いつ|何時|何日).{0,10}(?:反映|適用)|(?:反映|適用).{0,10}(?:いつ|何時|何日)",
                message,
            )
        ):
            return GuideReply(
                f"次の計画は{format_datetime(status.next_plan.effective_from)}から使えるよ。"
                f"「{PLAN_PAGE}」で「適用予定の学習計画」を確認してね。",
                _PLAN_LINK,
            )
        if error == MaterialUnrecordedBlockError:
            return GuideReply(
                f"「{PLAN_PAGE}」の「計画を作り直す」を開いてね。終えた予定だけ記録できるよ。"
                "選ばずに「そのまま計画を作り直す」でも進めるよ。",
                _PLAN_LINK,
            )
        if topic == GuideTopic.PLAN_ERROR and not re.search(
            r"ボタン|見つから|見当たら", message
        ):
            return GuideReply(
                f"「{PLAN_PAGE}」で何が出たか確認したいよ。{_ASK_ERROR}", _PLAN_LINK
            )
        if topic != GuideTopic.REPLAN:
            label = "現在の学習計画" if status.active_plan else "適用予定の学習計画"
            text = f"計画はもうできているよ。「{PLAN_PAGE}」の「{label}」で確認してね。"
            if topic == GuideTopic.PLAN_ERROR:
                text = "すでに計画があるので、新しく作るボタンは表示されないよ。作り直すには「計画を作り直す」を使ってね。"
            if status.next_plan:
                text += f"\n\n次の計画は{format_datetime(status.next_plan.effective_from)}から使えるよ。"
            if status.unreflected_changes:
                text += "\n\n変更が計画に反映されていないよ。「変更を反映して計画を作り直す」を押せるよ。"
            return GuideReply(text, _PLAN_LINK, (GuideTopic.REPLAN, GuideTopic.INDEX))
        label = "変更を反映して計画を作り直す" if status.unreflected_changes else "計画を作り直す"
        text = (
            f"「{PLAN_PAGE}」で「{label}」を押してね。\n\n"
            "- **今から**　これからの予定を作り直す。\n"
            "- **明日から**　今日の予定を残して作り直す。\n\n"
            "記録し忘れた勉強があれば、終えた予定を選んで一緒に記録できるよ。"
            "選ばずに進むときは「そのまま計画を作り直す」を押そう。"
        )
        if status.next_plan:
            text += f"\n\n次の計画は{format_datetime(status.next_plan.effective_from)}から使えるよ。"
        if status.unreflected_changes:
            text += "\n\n保存した変更は新しい計画に反映されるよ。"
        return GuideReply(text, _PLAN_LINK)

    if not target_exists:
        lead = (
            "計画の対象がないよ。まず、勉強する内容を追加しよう。"
            if topic == GuideTopic.PLAN_ERROR
            else "まず、勉強したいことを追加しよう。"
        )
        return GuideReply(
            f"{lead}\n\n{_REGISTER}",
            _TARGET_LINK,
            (GuideTopic.TARGET, GuideTopic.INDEX),
        )

    settings = ParticipantRepository(db_path).get_time_settings(participant_id)
    mode = settings.mode if settings else None
    missing = missing_plan_setup(
        has_targets=target_exists,
        mode=mode,
        has_time=mode != PlanningTimeMode.DETAILED
        or _has_time(db_path, participant_id, now),
    )
    if "mode" in missing:
        lead = (
            "計画の作り方を決めよう。"
            if topic == GuideTopic.PLAN_ERROR
            else "学習内容は追加されているよ。次は勉強できる時間を設定しよう。"
        )
        return GuideReply(
            f"{lead}\n\n{_NO_MODE}",
            _TIME_LINK,
            (GuideTopic.TIME, GuideTopic.INDEX),
        )
    if "availability" in missing:
        return GuideReply(
            _NO_AVAILABILITY, _TIME_LINK, (GuideTopic.TIME, GuideTopic.INDEX)
        )
    if topic == GuideTopic.PLAN_ERROR:
        return GuideReply(
            f"計画を作る準備はそろっているよ。{_CREATE}\n\n"
            f"見当たらなければ、{_ASK_ERROR}",
            _PLAN_LINK,
        )
    if topic in {GuideTopic.TODAY, GuideTopic.TODAY_MISSING, GuideTopic.REPLAN}:
        return GuideReply(
            f"まだ使える計画がないよ。まず計画を作ろう。\n\n{_CREATE}", _PLAN_LINK
        )
    return GuideReply(f"計画を作る準備ができたよ。{_CREATE}", _PLAN_LINK)
