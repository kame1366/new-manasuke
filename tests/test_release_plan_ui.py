"""Static safety regression for the plan page's generation entrypoints."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_plan_generation_invoked_only_inside_helper():
    source = (ROOT / "pages" / "02_plan.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "generate"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "generation_service"
    ]
    assert len(calls) == 1, "No button should independently generate twice"
    assert "traceback.format_exc" not in source
    assert '"DEBUG: "' not in source


def test_settings_are_grouped_into_tabs():
    source = (ROOT / "pages" / "01_learning_settings.py").read_text(encoding="utf-8")
    assert "tab_targets, tab_time, tab_archive = st.tabs(" in source
    assert '"goals": "目標"' not in source
    assert "達成期限を設定する" in source
    for section in ("with tab_targets:", "with tab_time:", "with tab_archive:"):
        assert section in source


def test_learning_target_form_has_no_per_target_time_policy_fields():
    source = (ROOT / "pages" / "01_learning_settings.py").read_text(encoding="utf-8")
    assert "普段の学習時間（分/回）" not in source
    assert "最低学習時間（分/回）" not in source
    assert "学習頻度（回/週）" not in source


def test_reflection_form_omits_record_toggle_and_placeholder_choice():
    source = (ROOT / "pages" / "03_today_and_results.py").read_text(encoding="utf-8")
    assert "学習結果を記録する" not in source
    assert "選択してください" not in source


def test_goal_decision_list_excludes_archived_goals():
    source = (ROOT / "services" / "plan_generation_application_service.py").read_text(encoding="utf-8")
    start = source.index("    def list_goals_for_decision(")
    end = source.index("    def continue_after_goal_decision(", start)
    assert "list_active_by_participant(" in source[start:end]


def test_summary_counts_by_id_and_excludes_moved_sources_cancellations_and_other_versions():
    from datetime import datetime, timedelta

    from domain.enums import PlanItemOrigin, PlanningTimeMode, StudyTargetKind
    from domain.models import Plan, PlanItem, StudyTarget
    from domain.time_rules import JST
    from ui.plan_coverage import (
        display_target_names,
        summarize_plan_targets,
        visible_plan_items,
    )

    now = datetime(2026, 12, 19, tzinfo=JST)
    plan = Plan(3, "p", 3, now, now, now + timedelta(days=7), 1, PlanningTimeMode.DAILY_TARGET, 60)
    def item(id, target, day, *, cancelled=False, moved_from=None, plan_id=3):
        return PlanItem(id=id, plan_id=plan_id, study_target_id=target, start_at=None, end_at=None,
                        study_date=now.date()+timedelta(days=day), sequence_in_day=id,
                        planned_minutes=10, origin=PlanItemOrigin.USER_CREATED if moved_from else PlanItemOrigin.SYSTEM_GENERATED,
                        is_cancelled=cancelled, cancelled_at=now if cancelled else None,
                        carried_from_plan_item_id=moved_from)
    summary = summarize_plan_targets(visible_plan_items(plan, [
        item(1, 10, 0), item(2, 10, 3, moved_from=1), item(3, 11, 1, cancelled=True),
        item(4, 11, 2, plan_id=2), item(5, 11, 7),
    ]))
    assert summary[10].count == 1 and summary[10].dates == (now.date()+timedelta(days=3),)
    assert summary[11].count == 0 and summary[11].cancelled_count == 1
    names = display_target_names([StudyTarget(10, "p", StudyTargetKind.THEME, "予習"),
                                  StudyTarget(11, "p", StudyTargetKind.THEME, "予習")])
    assert names[10] != names[11]
