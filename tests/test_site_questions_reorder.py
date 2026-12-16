from app.core.database import SessionLocal
from app.schemas.admin_site_content import AdminSiteQuestionWriteItem, AdminSiteQuestionsUpdateRequest
from app.services.catalog.site_content_service import SiteContentService


def test_reorder_and_insert_empty_questions_preserves_identity() -> None:
    db = SessionLocal()
    try:
        service = SiteContentService(db)
        initial = service.update_questions(AdminSiteQuestionsUpdateRequest(items=[
            AdminSiteQuestionWriteItem(question="", answer=""),
            AdminSiteQuestionWriteItem(question="Другой", answer="Ответ"),
        ]))
        first, second = initial.items
        result = service.update_questions(AdminSiteQuestionsUpdateRequest(items=[
            AdminSiteQuestionWriteItem(id=second.id, question=second.question, answer=second.answer),
            AdminSiteQuestionWriteItem(id=first.id, question="", answer=""),
            AdminSiteQuestionWriteItem(question="Новый"),
        ]))
        assert [item.id for item in result.items[:2]] == [second.id, first.id]
        assert [item.position for item in result.items] == [1, 2, 3]
        assert result.items[1].question == ""
    finally:
        db.rollback()
        db.close()
