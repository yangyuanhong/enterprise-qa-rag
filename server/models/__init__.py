"""
ORM 模型包：统一导出，方便其它模块 from models import User 使用。
"""
from models.user import User
from models.knowledge import KnowledgeBase
from models.document import Document, DocumentVersion
from models.index_task import IndexTask
from models.integration import IntegrationImport, IntegrationUpload
from models.image_task import IntegrationImageTask
from models.chat import ChatMessage, ChatSession
from models.wechat_preference import WechatPreference

__all__ = ['User', 'KnowledgeBase', 'Document', 'DocumentVersion', 'IndexTask',
           'IntegrationImport', 'IntegrationUpload', 'IntegrationImageTask',
           'ChatMessage', 'ChatSession', 'WechatPreference']
