"""Allowed app actions for opening unsaved learning-content forms."""

import re
from dataclasses import dataclass
from datetime import date

from domain.enums import StudyTargetKind, UnitType

ADD_CONTENT = "学習内容を追加"
SAVE_CONTENT = "追加する"
OPEN_ADD_CONTENT = "追加画面を開く"
CONSULT_CONTENT = "何を勉強するかマナに相談する"
KIND_LABELS = {
    StudyTargetKind.MATERIAL: "範囲を指定する",
    StudyTargetKind.THEME: "範囲を指定しない",
}
UNIT_WORDS = {"ページ": UnitType.PAGE, "問": UnitType.PROBLEM, "単語番号": UnitType.WORD,
              "セクション": UnitType.SECTION}


@dataclass(frozen=True)
class ContentDraft:
    title: str = ""
    kind: StudyTargetKind | None = None
    unit: UnitType | None = None
    span: tuple[int, int] | None = None
    purpose: str = ""
    deadline: date | None = None


def addition_request(text: str) -> ContentDraft | None:
    if (re.search(r"(?:登録|追加)(?:したい|するには|でき|方法)", text)
            and re.search(r"ページ数がない|範囲(?:を指定|の指定)?(?:が|は)?(?:できな|ない|なし)", text)):
        title = re.match(r"(.{1,80}?)を(?:学習内容に)?(?:登録|追加)", text)
        return ContentDraft(title[1] if title else "", StudyTargetKind.THEME)
    match = re.fullmatch(
        r"(.{1,120}?)(?:の|\s+)(\d{1,8})\s*[〜～~–-]\s*(\d{1,8})\s*"
        r"(ページ|問|単語番号|セクション|番)?を(?:学習内容に)?(?:追加|登録)したい(?:です)?[。！! ]*",
        text,
    )
    if match:
        title, start, end, unit = match.groups()
        return ContentDraft(title.strip(), StudyTargetKind.MATERIAL, UNIT_WORDS.get(unit), (int(start), int(end)))
    return None


def addition_instructions(draft: ContentDraft | None = None) -> str:
    if draft and draft.kind == StudyTargetKind.THEME:
        return (
            f"追加画面で「{KIND_LABELS[StudyTargetKind.THEME]}」を選べるよ。"
            "終わるまで進めたい勉強なら「終わるまで取り組む」、習慣にしたいなら「繰り返し取り組む」を選んでね。"
        )
    if draft and draft.span:
        return "名前と範囲を入力しておくよ。単位などを確認して「追加する」を押してね。"
    return (
        f"「{ADD_CONTENT}」で、ページなどが決まっていれば「{KIND_LABELS[StudyTargetKind.MATERIAL]}」、"
        f"なければ「{KIND_LABELS[StudyTargetKind.THEME]}」を選んでね。確認したら「{SAVE_CONTENT}」を押そう。"
    )
