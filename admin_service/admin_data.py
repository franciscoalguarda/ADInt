from decimal import Decimal
from sys import float_info

from sqlalchemy import CheckConstraint, Column, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import declarative_base

Base = declarative_base()
QUESTION_GRADE_FIELDS = tuple(f"question_{number}_max_grade" for number in range(1, 5))


class Exam(Base):
    __tablename__ = "exams"
    __table_args__ = (
        CheckConstraint("course_id > 0"),
        CheckConstraint("date < end_date AND end_date <= close_attendance_date"),
        *(CheckConstraint(f"{field} > 0 AND {field} <= {float_info.max}") for field in QUESTION_GRADE_FIELDS),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=False)
    close_attendance_date = Column(DateTime, nullable=False)
    course_id = Column(Integer, nullable=False)
    course = Column(String(200), nullable=False)
    enrollment_deadline = Column(DateTime, nullable=False)
    question_1_max_grade = Column(Float, nullable=False)
    question_2_max_grade = Column(Float, nullable=False)
    question_3_max_grade = Column(Float, nullable=False)
    question_4_max_grade = Column(Float, nullable=False)

    @property
    def max_grade(self):
        return sum(Decimal(str(getattr(self, field))) for field in QUESTION_GRADE_FIELDS)

    def __repr__(self):
        return f"<Exam(id={self.id}, course={self.course!r}, date={self.date})>"


class Enrollment(Base):
    __tablename__ = "enrolled_students"

    exam_id = Column(Integer, ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True)
    student_id = Column(Integer, primary_key=True)
