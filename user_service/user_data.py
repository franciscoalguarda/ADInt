from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, String, Table
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()
CIVIL_ID_LENGTH = 8

UserRoles = Table(
    "user_roles",
    Base.metadata,
    Column("user_id", Integer, ForeignKey("users.id"), primary_key=True),
    Column("role_id", Integer, ForeignKey("roles.id"), primary_key=True)
)

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    password = Column(String, nullable=False)

    roles = relationship(
        "Role",
        secondary=UserRoles,
        back_populates="users"
    )
    course_memberships = relationship(
        "UserCourse", back_populates="user", cascade="all, delete-orphan",
        passive_deletes=True,
    )
    student_identity = relationship(
        "StudentIdentity", uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )

    def __repr__(self):
        return "<User(id=%d, name='%s')>" % (self.id, self.name)

class Role(Base):
    __tablename__ = "roles"
    
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)

    users = relationship(
        "User",
        secondary=UserRoles,
        back_populates="roles"
    )

    def __repr__(self):
        return "<Role(id=%d, name='%s')>" % (self.id, self.name)


class StudentIdentity(Base):
    __tablename__ = "student_identities"
    __table_args__ = (
        CheckConstraint(
            f"length(CAST(civil_id_number AS BLOB)) = {CIVIL_ID_LENGTH} "
            f"AND civil_id_number GLOB '{'[0-9]' * CIVIL_ID_LENGTH}'"
        ),
    )

    student_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, autoincrement=False,
    )
    civil_id_number = Column(String, nullable=False, unique=True)


class Course(Base):
    __tablename__ = "courses"
    __table_args__ = (
        CheckConstraint("name = trim(name) AND length(name) > 0"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False, unique=True)


class UserCourse(Base):
    __tablename__ = "user_courses"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    course_id = Column(Integer, ForeignKey("courses.id"), primary_key=True)

    user = relationship("User", back_populates="course_memberships")
    course = relationship("Course")
