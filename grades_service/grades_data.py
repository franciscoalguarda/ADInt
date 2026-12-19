from sqlalchemy import Boolean, CheckConstraint, Column, Float, Integer, UniqueConstraint
from sqlalchemy.orm import declarative_base


MAX_IDENTIFIER = 2**63 - 1
MAX_FINITE_GRADE = 1.7976931348623157e308

Base = declarative_base()


class QuestionGrade(Base):
    __tablename__ = "question_grades"
    __table_args__ = (
        UniqueConstraint("exam_id", "sheet_id", "question_number"),
        CheckConstraint(f"exam_id BETWEEN 1 AND {MAX_IDENTIFIER}"),
        CheckConstraint(f"sheet_id BETWEEN 1 AND {MAX_IDENTIFIER}"),
        CheckConstraint("question_number BETWEEN 1 AND 4"),
        CheckConstraint(f"grade >= 0 AND grade <= {MAX_FINITE_GRADE}"),
        CheckConstraint(f"revision BETWEEN 1 AND {MAX_IDENTIFIER}"),
    )

    id = Column(Integer, primary_key=True)
    exam_id = Column(Integer, nullable=False)
    sheet_id = Column(Integer, nullable=False)
    question_number = Column(Integer, nullable=False)
    grade = Column(Float, nullable=False)
    revision = Column(Integer, nullable=False)
    reviewed = Column(Boolean, nullable=False, default=False)
