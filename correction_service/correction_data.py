from hashlib import sha256

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, ForeignKeyConstraint, Integer, JSON,
    LargeBinary, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import declarative_base, deferred, relationship

Base = declarative_base()
MAX_GRADE_REVISION = 2**63 - 1


def get_pdf_sha256(context):
    return sha256(context.get_current_parameters()["pdf_file"]).hexdigest()


class ProfessorAssignment(Base):
    __tablename__ = "professor_assignment"
    __table_args__ = (
        UniqueConstraint("exam_id", "professor_id"),
        CheckConstraint("question_number BETWEEN 1 AND 4"),
        CheckConstraint("exam_id > 0 AND professor_id > 0"),
    )

    id = Column(Integer, primary_key=True)
    professor_id = Column(Integer, nullable=False)
    exam_id = Column(Integer, nullable=False)
    question_number = Column(Integer, nullable=False)


class ExamPublication(Base):
    __tablename__ = "exam_publications"
    __table_args__ = (CheckConstraint("exam_id > 0"),)

    exam_id = Column(Integer, primary_key=True)
    release_at = Column(DateTime, nullable=False)
    last_synced_at = Column(DateTime, nullable=True)


class SheetIncident(Base):
    __tablename__ = "sheet_incidents"
    __table_args__ = (
        CheckConstraint("exam_id > 0 AND sheet_id > 0"),
        CheckConstraint("reason IN ('lost', 'damaged', 'incomplete', 'unknown')"),
    )

    exam_id = Column(Integer, primary_key=True)
    sheet_id = Column(Integer, primary_key=True)
    reason = Column(String(16), nullable=False)
    confirmed = Column(Boolean, nullable=False, default=False)
    resolved = Column(Boolean, nullable=False, default=False)
    reported_answer_id = Column(Integer, ForeignKey("question_corrections.id"), nullable=True)
    last_synced_at = Column(DateTime, nullable=True)


class ExamCorrectionPdf(Base):
    __tablename__ = "exam_correction_pdfs"
    __table_args__ = (
        CheckConstraint("exam_id > 0"),
        UniqueConstraint("id", "exam_id"),
        UniqueConstraint("exam_id", "pdf_sha256"),
    )

    id = Column(Integer, primary_key=True)
    exam_id = Column(Integer, nullable=False)
    filename = Column(String(255), nullable=False)
    pdf_file = deferred(Column(LargeBinary, nullable=False))
    pdf_sha256 = Column(String(64), nullable=False, default=get_pdf_sha256)
    needs_review = Column(Boolean, nullable=False, default=False)
    review_issues = Column(JSON, nullable=False, default=list)
    unidentified_pages_confirmed = Column(Boolean, nullable=False, default=False, server_default="0")
    sheets = relationship(
        "ScannedSheet", order_by="ScannedSheet.sheet_id", cascade="all, delete-orphan",
    )
    corrections = relationship(
        "QuestionCorrection", back_populates="source", cascade="all, delete-orphan"
    )


class ScannedSheet(Base):
    __tablename__ = "scanned_sheets"
    __table_args__ = (CheckConstraint("sheet_id > 0"),)

    exam_correction_pdf_id = Column(
        Integer, ForeignKey("exam_correction_pdfs.id", ondelete="CASCADE"), primary_key=True,
    )
    sheet_id = Column(Integer, primary_key=True)
    ready = Column(Boolean, nullable=False)
    review_issues = Column(JSON, nullable=False, default=list)


class QuestionCorrection(Base):
    __tablename__ = "question_corrections"
    __table_args__ = (
        ForeignKeyConstraint(
            ("exam_correction_pdf_id", "exam_id"),
            ("exam_correction_pdfs.id", "exam_correction_pdfs.exam_id"),
        ),
        UniqueConstraint("exam_id", "sheet_id", "question_number"),
        CheckConstraint("question_number BETWEEN 1 AND 4"),
        CheckConstraint("sheet_id > 0"),
        CheckConstraint("professor_id > 0"),
        CheckConstraint(f"grade_revision BETWEEN 0 AND {MAX_GRADE_REVISION}"),
        CheckConstraint("synced_grade_revision BETWEEN 0 AND grade_revision"),
        CheckConstraint(
            "(evaluated = 0 AND grade IS NULL AND grade_percentage IS NULL AND grade_revision = 0) OR "
            "(evaluated = 1 AND grade IS NOT NULL AND grade >= 0 "
            "AND grade_percentage IS NOT NULL AND grade_percentage BETWEEN 0 AND 100 AND grade_revision > 0)"
        ),
    )

    id = Column(Integer, primary_key=True)
    exam_correction_pdf_id = Column(Integer, nullable=False)
    exam_id = Column(Integer, nullable=False)
    sheet_id = Column(Integer, nullable=False)
    question_number = Column(Integer, nullable=False)
    professor_id = Column(Integer, nullable=True)
    page_pdf_file = deferred(Column(LargeBinary, nullable=False))
    page_png_file = deferred(Column(LargeBinary, nullable=False))
    evaluated = Column(Boolean, nullable=False, default=False)
    grade = Column(Float, nullable=True)
    previous_grade = Column(Float, nullable=True)
    corrected_at = Column(DateTime, nullable=True)
    grade_percentage = Column(Float, nullable=True)
    grade_revision = Column(Integer, nullable=False, default=0)
    synced_grade_revision = Column(Integer, nullable=False, default=0)
    comment = Column(Text, nullable=False, default="")
    source = relationship("ExamCorrectionPdf", back_populates="corrections")


class ReviewRequest(Base):
    __tablename__ = "review_requests"
    __table_args__ = (
        UniqueConstraint("exam_id", "sheet_id"),
        CheckConstraint("exam_id > 0 AND sheet_id > 0"),
        CheckConstraint("reviewer_id IS NULL OR reviewer_id > 0"),
        CheckConstraint(
            "status IN ('requested', 'assigned', 'in_progress', 'awaiting_sync', 'completed')"
        ),
    )

    id = Column(Integer, primary_key=True)
    exam_id = Column(Integer, nullable=False)
    sheet_id = Column(Integer, nullable=False)
    reviewer_id = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False, default="requested")
    requested_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    review_pdf_file = deferred(Column(LargeBinary, nullable=True))


class QuestionReview(Base):
    __tablename__ = "question_reviews"
    __table_args__ = (
        UniqueConstraint("review_request_id", "question_correction_id"),
        CheckConstraint("grade IS NULL OR grade >= 0"),
        CheckConstraint("grade_percentage IS NULL OR grade_percentage BETWEEN 0 AND 100"),
    )

    id = Column(Integer, primary_key=True)
    review_request_id = Column(
        Integer, ForeignKey("review_requests.id", ondelete="CASCADE"), nullable=False,
    )
    question_correction_id = Column(
        Integer, ForeignKey("question_corrections.id", ondelete="CASCADE"), nullable=False,
    )
    grade = Column(Float, nullable=True)
    previous_grade = Column(Float, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    grade_percentage = Column(Float, nullable=True)
    comment = Column(Text, nullable=False, default="")
