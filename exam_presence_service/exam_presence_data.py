from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import declarative_base


Base = declarative_base()
CIVIL_ID_LENGTH = 8


class StudentExamAttendance(Base):
    __tablename__ = "student_exam_attendance"
    __table_args__ = (
        UniqueConstraint("sheet_id", name="uq_attendance_sheet"),
        CheckConstraint(
            "typeof(exam_id) = 'integer' AND exam_id > 0 "
            "AND typeof(student_id) = 'integer' AND student_id > 0 "
            "AND typeof(sheet_id) = 'integer' AND sheet_id > 0",
            name="ck_attendance_positive_ids",
        ),
        CheckConstraint(
            f"length(CAST(civil_id_number AS BLOB)) = {CIVIL_ID_LENGTH} "
            f"AND civil_id_number GLOB '{'[0-9]' * CIVIL_ID_LENGTH}'",
            name="ck_attendance_civil_id_number",
        ),
    )

    exam_id = Column(Integer, primary_key=True)
    student_id = Column(Integer, primary_key=True)
    sheet_id = Column(Integer, nullable=False)
    civil_id_number = Column(String(CIVIL_ID_LENGTH), nullable=False)
    registered_at = Column(DateTime, nullable=False, server_default=func.current_timestamp())
