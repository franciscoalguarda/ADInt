from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base


Base = declarative_base()


class LogEvent(Base):
    __tablename__ = "log_events"

    event_id = Column(Integer, primary_key=True)
    client = Column(String(128), nullable=False)
    server = Column(String(128), nullable=False)
    method = Column(String(16), nullable=False)
    path = Column(String(2048), nullable=False)
    user_id = Column(String(19), nullable=True)
    resource_type = Column(String(64), nullable=True)
    resource_id = Column(String(19), nullable=True)
