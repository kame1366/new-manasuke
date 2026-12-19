from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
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
from repositories.study_result_repository import StudyResultRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatus
from services.remaining_study_service import study_date
from ui.formatters import format_datetime
from ui.messages import user_message_for_exception
from ui.navigation import (
    HOME_PAGE,
    PLAN_PAGE,
    RECORDS_PAGE,
    SETTINGS_PAGE,
    SETTINGS_TABS,
)
from ui.readiness import (
    SAVE_TIME_MODE_LABEL,
    TIME_MODE_LABELS,
    WEEKDAY_TARGET_LABEL,
    WEEKEND_TARGET_LABEL,
    has_available_time,
    missing_plan_setup,
    visible_attempt,
    visible_today_items,
)

QUESTION_EXAMPLE = "最初に何をすればいい？"
HELP_COMMAND = "/help"
SELECT_TASK_LABEL = "マナで記録・変更"
SELECT_GROUP_LABEL = "マナでまとめて記録"

_TARGET_SETTINGS = f"「{SETTINGS_PAGE}」→「{SETTINGS_TABS['targets']}」"
_TIME_SETTINGS = f"「{SETTINGS_PAGE}」→「{SETTINGS_TABS['time']}」"
_REGISTER = f"{_TARGET_SETTINGS}で「＋ 学習タスクを新規登録」を開いてね。"
_CREATE = f"「{PLAN_PAGE}」で「学習計画を作成する」を押してね。"
_TODAY = f"「{HOME_PAGE}」の「今日の予定」で確認してね。"
_RECORDS = f"「{RECORDS_PAGE}」で勉強した結果を確認できるよ。"
_ASK_ERROR = "画面に出ているメッセージをそのまま教えてね。"
_NO_MODE = (
    f"{_TIME_SETTINGS}で時間設定モードを選び、「{SAVE_TIME_MODE_LABEL}」を押してね。"
)
_NO_AVAILABILITY = (
    "時間帯を使って計画する設定になっているよ。勉強できる時間帯の登録が必要だよ。"
    f"\n\n{_TIME_SETTINGS}の「毎週の学習時間」か「日付ごとの時間調整」で登録してね。"
)
_GOAL_DECISION = (
    "「目標の期限条件を選んでください。」という画面で、期限をどう扱うか決めてね。"
    "\n\n選んだら「この条件で計画生成を続行」を押そう。"
)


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
    GuideTopic.TARGET: "学習タスク",
    GuideTopic.TIME: "時間設定",
    GuideTopic.PLAN: "計画",
    GuideTopic.TODAY: "今日の予定",
    GuideTopic.RECORD: "記録",
    GuideTopic.COMPLETE: "/完了 の使い方",
    GuideTopic.PARTIAL: "/途中まで の使い方",
    GuideTopic.NOT_DONE: "/未着手 の使い方",
    GuideTopic.CORRECT: "訂正",
    GuideTopic.SCHEDULE_EDIT: "予定変更",
    GuideTopic.REPLAN: "再計画",
    GuideTopic.ARCHIVE: "アーカイブ・復元",
    GuideTopic.REASON: "計画の理由",
    GuideTopic.UNKNOWN: "エラー",
    GuideTopic.INDEX: "使い方一覧",
}

GUIDE_BUTTON_LABELS = TOPIC_LABELS | {
    GuideTopic.START: "最初の手順",
    GuideTopic.TARGET: "タスクを登録",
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


@dataclass(frozen=True)
class GuideReply:
    text: str
    link: GuideLink | None = None
    topics: tuple[GuideTopic, ...] = (GuideTopic.INDEX,)
    draft_command: str | None = None


_TARGET_LINK = GuideLink(SETTINGS_PAGE, "学習タスクを開く", "targets")
_TIME_LINK = GuideLink(SETTINGS_PAGE, "時間設定を開く", "time")
_ARCHIVE_LINK = GuideLink(SETTINGS_PAGE, "アーカイブ・復元を開く", "archive")
_PLAN_LINK = GuideLink(PLAN_PAGE, "学習計画を開く")
_HOME_LINK = GuideLink(HOME_PAGE, "ホームを開く")
_RECORDS_LINK = GuideLink(RECORDS_PAGE, "過去の記録を開く")

_INDEX_TOPICS = tuple(topic for _, topics in GUIDE_MENU_GROUPS for topic in topics)
_MANA_TOPICS = tuple(topic for _, topics in MANA_MENU_GROUPS for topic in topics)
_RECORD_TOPICS = (
    GuideTopic.COMPLETE,
    GuideTopic.PARTIAL,
    GuideTopic.NOT_DONE,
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
    if re.search(r"アーカイブ|復元", text) and (
        help_requested or re.search(r"したい|戻したい|戻す|した教材", text)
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
    if re.search(r"再計画", text) and (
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
    if re.search(r"(?:教材|問題集|学習タスク|テーマ).{0,12}(?:登録|追加)したい", text):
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
    if _REFERENCE.search(text):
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
    if mode == PlanningTimeMode.DETAILED:
        return (
            f"今は時刻つきの計画を作る設定だよ。{_TIME_SETTINGS}で、勉強できる時間帯を登録しよう。\n\n"
            "- **毎週同じ時間**なら「毎週の学習時間」で入力して「変更を保存」。\n"
            "- **特定の日だけ**なら「日付ごとの時間調整」で「＋ 時間を登録」。"
            "「学習できる時間」を選んで「時間を登録」。"
        )
    if mode == PlanningTimeMode.DAILY_TARGET:
        return (
            "今は1日の勉強時間を目安にする設定だよ。\n\n"
            f"{_TIME_SETTINGS}で「{WEEKDAY_TARGET_LABEL}」と「{WEEKEND_TARGET_LABEL}」を入力し、「{SAVE_TIME_MODE_LABEL}」を押してね。"
        )
    if mode == PlanningTimeMode.UNSPECIFIED:
        return (
            f"「{TIME_MODE_LABELS[mode]}」が選ばれているよ。時間帯や1日の目安は入力しなくて大丈夫。\n\n"
            f"方式を変えるときは{_TIME_SETTINGS}で選び直して「{SAVE_TIME_MODE_LABEL}」を押してね。"
        )
    return (
        "どんな計画を作りたいかで、3つの方式から選ぼう。\n\n"
        f"- **何時から勉強するか決めたい**\n  「{TIME_MODE_LABELS[PlanningTimeMode.DETAILED]}」を選び、時間帯を登録する。\n"
        f"- **1日の勉強量だけ決めたい**\n  「{TIME_MODE_LABELS[PlanningTimeMode.DAILY_TARGET]}」を選び、平日・休日の目安を分で入力する。\n"
        f"- **時間は決めたくない**\n  「{TIME_MODE_LABELS[PlanningTimeMode.UNSPECIFIED]}」を選ぶ。時間の入力は不要。\n\n"
        f"{_TIME_SETTINGS}で選び、「{SAVE_TIME_MODE_LABEL}」を押してね。"
    )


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
    introduction = "勉強した結果をマナに送ってね。"
    if status is not None and status.active_plan is None:
        introduction = "まだ使える計画がないよ。計画が始まったら、結果を記録しよう。"

    if topic == GuideTopic.RECORD:
        return GuideReply(
            introduction
            + "\n\nたとえば予定どおり終わったら、`/完了 数学ワーク` と送るよ（数学ワークは例）。"
            "\n\n予定が1件に決まり、必要な入力がそろえばその場で保存するよ。"
            "選択欄が出たら、予定を選んで「記録を保存」を押してね。"
            f"\n\n予定から選ぶなら「{PLAN_PAGE}」で「{SELECT_TASK_LABEL}」を押してね。"
            f"連続する予定をまとめて記録するなら「{SELECT_GROUP_LABEL}」を選び、結果を送ってから「まとめて記録を保存」を押してね。"
            "\n\n結果に合う項目を選ぶと、送り方を確認できるよ。",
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
            "途中まで進んだときに使うよ。教材なら、最後に終えた位置を伝えてね。",
            "/途中まで 数学ワーク 15ページまで",
            "/途中まで",
        ),
        GuideTopic.NOT_DONE: (
            "予定の勉強に取り組めなかったときに使うよ。",
            "/未着手 数学ワーク",
            "/未着手",
        ),
    }
    description, example, command = examples[topic]
    if status is not None and status.active_plan is None:
        description = introduction + "\n\n" + description
    theme_note = (
        "\n\n時間の目標があるテーマは、取り組んだ分数も入力してね。"
        if status is None
        or any(t.kind == StudyTargetKind.THEME for t in targets.values())
        else ""
    )
    return GuideReply(
        f"{description}\n\n**入力例**（数学ワークは仮の名前）\n\n`{example}`\n\n"
        "予定が1件に決まり、入力がそろえばその場で保存するよ。"
        f"選択欄が出たら、確認して「記録を保存」。{theme_note}",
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
            "画面右下の「マナに聞く」を押すと、マナにメッセージを送れるよ。"
            "下から知りたい使い方を選んでね。",
            topics=_MANA_TOPICS,
        )
    if topic == GuideTopic.MANA_COMMANDS:
        commands = "\n".join(
            f"- `{command}`　{description}"
            for command, description in command_details.items()
        )
        return GuideReply(
            "「コマンド」を押すか、入力欄で `/` と打ってね。候補を選ぶと入力欄に入るよ。"
            "必要な名前や進捗を加えて、確認してから送ろう。\n\n"
            f"{commands}\n\n"
            "たとえば `/完了 数学ワーク` のように送るよ（教材名は例）。"
            "予定が1件に決まり、入力がそろえばその場で記録するよ。",
            topics=(
                GuideTopic.RECORD,
                GuideTopic.CORRECT,
                GuideTopic.MANA,
                GuideTopic.INDEX,
            ),
        )
    if topic == GuideTopic.MANA_ADVICE:
        return GuideReply(
            "自分の学習計画や記録をもとに、何から取り組むか、どう進めるかを相談できるよ。"
            "\n\n**相談の例**（教材名は例）\n"
            "- 今日の予定の数学ワーク、疲れて全部できそうにない\n"
            "- 今日の実績を振り返って、次にどう活かせばいい？\n\n"
            "日付やタスク名を伝えると相談しやすいよ。AI相談には利用回数の上限があるよ。",
            topics=(GuideTopic.TODAY, GuideTopic.MANA, GuideTopic.INDEX),
        )
    if topic == GuideTopic.MANA_REFLECTION:
        return GuideReply(
            "勉強が終わったら「振り返る」と送ってね。マナが今日の気づきや、次に活かせそうなことを聞くよ。"
            "\n\n「今日はここまで」と送ったり、勉強の記録を終えたりしたときに案内が出ることもあるよ。"
            "案内が出たときは「今は振り返らない」も選べるよ。",
            topics=(GuideTopic.MANA_ADVICE, GuideTopic.MANA, GuideTopic.INDEX),
        )
    if topic == GuideTopic.MANA_REMAINDER:
        return GuideReply(
            "途中まで・未着手の記録をしたあと、残りの勉強を調整できる場合があるよ。\n\n"
            "1. 「残りを調整する」が出たら押す。\n"
            "2. 「今日もう少し進める」や「別の日に回す」などから選ぶ。\n"
            "3. 変更案が出たら確認して「反映する」。取りやめるなら「キャンセル」。",
            topics=(
                GuideTopic.RECORD,
                GuideTopic.SCHEDULE_EDIT,
                GuideTopic.MANA,
                GuideTopic.INDEX,
            ),
        )
    if topic == GuideTopic.TARGET:
        return GuideReply(
            f"{_REGISTER}\n\n"
            "1. 問題集など、ページや問題番号で進むものは「教材」。英作文の練習などは「テーマ」を選ぶ。\n"
            "2. 学習タスク名を入力。教材なら「学習単位」「開始位置」「終了位置」も選ぶ。\n"
            "3. 「学習タスクを登録」を押す。",
            _TARGET_LINK,
            (GuideTopic.TIME, GuideTopic.INDEX),
        )
    if topic == GuideTopic.GOAL:
        return GuideReply(
            f"テスト日など、終わらせたい期限があれば{_TARGET_SETTINGS}で「達成期限を設定する」を選んでね。期限なしでも登録できるよ。"
            "\n\n登録済みのタスクは「✏️ 登録済みの学習タスクを編集」から選んで、変更を保存しよう。",
            _TARGET_LINK,
        )
    if topic == GuideTopic.POLICY:
        return GuideReply(
            f"通常・最低ラインの入力は不要だよ。{_TIME_SETTINGS}で勉強時間の決め方を選んでね。",
            _TIME_LINK,
            (GuideTopic.TIME, GuideTopic.INDEX),
        )
    if topic == GuideTopic.ARCHIVE:
        location = f"「{SETTINGS_PAGE}」→「{SETTINGS_TABS['archive']}」"
        restore = re.search(
            r"戻[しす]|復元(?:したい|する|方法|でき)|/help\s+復元", message
        )
        archive = re.search(r"アーカイブ(?:したい|する|方法)|対象から外", message)
        if restore:
            return GuideReply(
                f"また使いたいタスクは、{location}を開いてね。"
                "\n\n「アーカイブ済み」で対象を探して「復元」を押そう。"
                "\n\n次回の計画作成・再計画から使えるようになるよ。関連する目標の設定も必要に応じて確認してね。",
                _ARCHIVE_LINK,
            )
        if archive:
            return GuideReply(
                f"使わなくなったタスクは、{location}でしまえるよ。"
                "\n\n「学習中」で対象を選び、「アーカイブ」→「アーカイブする」。"
                "\n\n勉強の記録は残るよ。次回の計画作成・再計画から対象外になり、関連する有効な目標もアーカイブされるよ。",
                _ARCHIVE_LINK,
            )
        return GuideReply(
            f"使わないタスクをしまったり、戻したりできるよ。{location}を開いてね。\n\n"
            "- **しまう**　「学習中」で「アーカイブ」→「アーカイブする」。\n"
            "- **戻す**　「アーカイブ済み」で「復元」。\n\n"
            "勉強の記録は残るよ。変更は次の計画作成・再計画で反映されるよ。",
            _ARCHIVE_LINK,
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
            "この予定はもう記録済みだよ。直すなら、次の手順で進めよう。\n\n"
            if error == StudyResultAlreadyExistsError
            else "間違えて記録したときは、次の手順で直せるよ。\n\n"
        )
        return GuideReply(
            prefix + f"1. チャットで `{correction_command}` を送る。\n"
            "2. 直したい記録を選んで、結果を入力し直す。\n"
            "3. 「この内容で記録を訂正する」にチェックして「訂正を保存」。\n\n"
            "同じ教材で後の予定も記録済みだと、訂正できないことがあるよ。",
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
            "\n   時刻なら「この予定を18時に移して」、長さなら「この予定を15分にして」と送れるよ。"
            if status
            and status.active_plan
            and status.active_plan.time_mode == PlanningTimeMode.DETAILED
            else ""
        )
        return GuideReply(
            "予定を別の日に移したいときは、移す予定を選んでマナに伝えてね。\n\n"
            f"1. 「{PLAN_PAGE}」の「7日間の予定」で「{SELECT_TASK_LABEL}」を押す。\n"
            f"2. 「この予定を明後日に移して」と送る（例）。{timing}\n"
            "3. 変更案を確認して「反映する」を押す。",
            _PLAN_LINK,
        )
    if topic == GuideTopic.REASON:
        return GuideReply(
            "どの日の、どの勉強をする理由が知りたい？\n\n"
            "たとえば「なぜ明日に数学ワークをやるの？」と聞いてね。"
            "計画に保存されている理由を確認するよ。",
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
        if status is not None and not any(
            target.archived_at is None for target in targets.values()
        ):
            return GuideReply(
                f"先に、勉強する教材やテーマを登録しよう。{_REGISTER}\n\n"
                "登録すると、時刻つき・1日の目安・時間指定なしの3つから選べるようになるよ。",
                _TARGET_LINK,
                (GuideTopic.TARGET, GuideTopic.INDEX),
            )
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
            f"今は勉強するタスクがないよ。新しく登録するか、以前のタスクを復元しよう。\n\n{_REGISTER}",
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
        if topic == GuideTopic.REPLAN:
            blocking = StudyResultRepository(db_path).find_material_unrecorded_started(
                participant_id=participant_id, now=now
            )
            if blocking:
                examples = "\n".join(
                    f"- {targets[item.study_target_id].title}（{study_date(item):%m/%d}）"
                    for item in blocking[:3]
                    if item.study_target_id in targets
                )
                details = (
                    f"\n\nまだ記録していない予定（一部）\n\n{examples}"
                    if examples
                    else ""
                )
                return GuideReply(
                    f"先に教材の勉強結果を記録しよう。記録が入っていない予定が{len(blocking)}件あるよ。"
                    f"{details}\n\n記録が済んだら、もう一度「再計画」を試してね。",
                    topics=(GuideTopic.RECORD, GuideTopic.INDEX),
                )
        if error == MaterialUnrecordedBlockError:
            return GuideReply(
                f"今は再計画に必要な記録がそろっているよ。「{PLAN_PAGE}」の「再計画」からもう一度試してね。",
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
                text = "すでに計画があるので、新しく作るボタンは表示されないよ。作り直すには「再計画」を使ってね。"
            if status.next_plan:
                text += f"\n\n次の計画は{format_datetime(status.next_plan.effective_from)}から使えるよ。"
            if status.active_has_changes or status.next_has_changes:
                text += "\n\n学習設定を変更しているよ。新しい設定で計画を作り直すなら「再計画」を使ってね。"
            return GuideReply(text, _PLAN_LINK, (GuideTopic.REPLAN, GuideTopic.INDEX))
        text = (
            f"「{PLAN_PAGE}」で「再計画」を開いてね。\n\n"
            "- **今から**　これからの予定を作り直す。\n"
            "- **明日から**　今日の予定を残して作り直す。\n\n"
            "どちらかを選んで「再計画を実行」を押そう。"
        )
        if status.next_plan:
            text += f"\n\n次の計画は{format_datetime(status.next_plan.effective_from)}から使えるよ。"
        if status.active_has_changes or status.next_has_changes:
            text += "\n\n保存した学習設定の変更も、新しい計画に反映されるよ。"
        return GuideReply(text, _PLAN_LINK)

    if not target_exists:
        lead = (
            "計画に使える学習タスクがないよ。まず、勉強する教材やテーマを登録しよう。"
            if topic == GuideTopic.PLAN_ERROR
            else "まず、勉強したい教材やテーマを登録しよう。"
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
            "時間設定モードがまだ保存されていないよ。"
            if topic == GuideTopic.PLAN_ERROR
            else "学習タスクは登録済みだよ。次は勉強時間の決め方を選ぼう。"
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
