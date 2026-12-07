from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import declarative_base

Base = declarative_base()

class Exam(Base):
    __tablename__ = "exams"
    __table_args__ = (CheckConstraint("course_id > 0"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(DateTime, nullable=False)
    course_id = Column(Integer, nullable=False)
    course = Column(String(200), nullable=False)
    enrollment_deadline = Column(DateTime, nullable=False)

    def __repr__(self):
        return f"<Exam(id={self.id}, course={self.course!r}, date={self.date})>"


class Enrollment(Base):
    __tablename__ = "enrolled_students"

    exam_id = Column(Integer, ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True)
    student_id = Column(Integer, primary_key=True)
