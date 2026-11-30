from sqlalchemy import BigInteger, Column, JSON, String
from sqlalchemy.orm import declarative_base


Base = declarative_base()


class ProxySession(Base):
    __tablename__ = "proxy_sessions"

    token_hash = Column(String(64), primary_key=True)
    user_id = Column(BigInteger, nullable=False)
    roles = Column(JSON, nullable=False)
    active_role = Column(String(32), nullable=True)
    expires_at = Column(BigInteger, nullable=False)
