# -*- coding: utf-8 -*-
import mod.client.extraClientApi as clientApi

from SpringTaskScripts.modCommon.modConfig import MOD_NAMESPACE
from .BaseDB import BaseDB, DB_CHANGE_EVENT
from .dto.DBDTO import DBDTO
from .dto.ResponseBatchDTO import ResponseBatchDTO
from .dto.ResponseDTO import ResponseDTO
from .utils.MessageQueue import MessageQueue
from ..Network.NotifyManage import NotifyToServer, AllowNotify
from ..Network.client.NotifyClient import NotifyClient
from ..core.log.Log import logger


PRIVATE_CONVERT_LOCK_KEY = '__modsdkspring_db_private_convert_lock_key__'


class ClientDB(BaseDB):

    def __init__(self):
        super(ClientDB, self).__init__()
        factory = clientApi.GetEngineCompFactory()
        levelId = clientApi.GetLevelId()

        # 缓存的本地玩家 UID
        self.uid = ''

        # 用于调用网易存储接口
        comp = factory.CreateConfigClient(levelId)
        self.set = comp.SetConfigData
        self.get = comp.GetConfigData

        # 用于超时重传
        comp = factory.CreateGame(levelId)
        self.addTimer = comp.AddTimer
        self.cancelTimer = comp.CancelTimer
        # 超时定时器按 key 管理
        self.timerDict = {}

        # 用于解决山头环境下，客户端数据未按存档隔离的问题
        self._clearPrivateKeys = None
        self._clearPublicKeys = None
        self._clearAfterFunc = None

        # 用于订阅转换的钩子函数
        self._hook = None
        self._hookKeys = None
        self._privateConvertLockKey = ''
        self._privateConvertLockWaitKeys = set()

        # 订阅的 key
        self._subscribe = ''
        NotifyClient.getSystem().ListenForEvent(clientApi.GetEngineNamespace(), clientApi.GetEngineSystemName(), "OnLocalPlayerStopLoading", self, self._onLocalPlayerStopLoading, 10)

    def _set(self, dto):
        # type: (DBDTO) -> bool
        # 客户端也要拼接 UID，以实现全局数据和私有数据的同名键共存
        key = dto.key + dto.uid

        # 获取修改前数据
        nowDTO = self._get(dto.key, dto.uid)

        # 客户端不需要检查版本（由网易接口保证服务端发到客户端的顺序性，服务端发过来的，一定是最新的）
        result = self.set(key, dto.parseToSave(), False)

        # 借由通信系统发送本地广播事件，通知该 MOD 内的数据变化
        NotifyClient.getSystem().BroadcastEvent(DB_CHANGE_EVENT, {
            'key': key,             # 拼接 UID 后的真实的 key
            'newValue': dto.value,
            'oldValue': nowDTO.value,
            'extraValue': dto.extraValue
        })
        return result

    def _get(self, key, uid):
        """
        因为这里直接取的本地数据，用本地数据构造 dto，所以在服务端还没有返回给客户端的时候，客户端此时对数据的任何操作，均无效（客户端取的 version 均未改变）
        """
        uid = str(uid)
        tempDict = self.get(key + uid, False)
        if tempDict is None:
            tempDict = {}
        tempDict[DBDTO.KEY] = key
        dto = DBDTO.parseToObject(tempDict)
        dto.uid = uid
        return dto

    # noinspection PyMethodMayBeStatic
    def _pushAndSendDTO(self, dto):
        isEmpty = MessageQueue.isEmpty(dto.key)
        MessageQueue.push(dto)
        if isEmpty:
            # 只有之前是空队列，才会发送请求到服务端，避免重复发送
            _sendDBMessage(dto.key)

    def insert(self, key, value, isPrivate=False, extraValue=None):
        # type: (str, '(dict | None)', bool, dict) -> None
        """
        插入数据
        key: 标识符
        value: 数据字典
        isPrivate: 是否为本地玩家的私有数据
        extraValue: 额外的字典值，用于在事件回调中传递自定义的额外数据。此数据不会持久化保存
        备注：key 如果已存在，则为更新数据
        """
        if value is None:
            value = {}

        dto = self._get(key, self.getUID() if isPrivate else '')
        dto.value = value
        dto.operation = DBDTO.INSERT
        if isinstance(extraValue, dict):
            dto.extraValue = extraValue
        self._pushAndSendDTO(dto)

    def delete(self, key, isPrivate=False, extraValue=None):
        # type: (str, bool, dict) -> None
        """
        删除数据
        key: 标识符
        isPrivate: 是否为本地玩家的私有数据
        extraValue: 额外的字典值，用于在事件回调中传递自定义的额外数据。此数据不会持久化保存
        备注：受限于网易接口，客户端只能做到将 key 对应的数据清空为 {}，key 本身依然存在
        """
        dto = self._get(key, self.getUID() if isPrivate else '')
        dto.value = {}
        dto.operation = DBDTO.DELETE
        if isinstance(extraValue, dict):
            dto.extraValue = extraValue
        self._pushAndSendDTO(dto)

    def _syncDelete(self, key, isPrivate=False, extraValue=None):
        # type: (str, bool, dict) -> bool
        """
        同步删除数据，不经过服务端，无事件广播，重置版本号，仅供框架内部在特殊情况下调用
        """
        dto = self._get(key, self.getUID() if isPrivate else '')
        dto.value = {}
        dto.operation = DBDTO.DELETE
        dto.version = 0
        if isinstance(extraValue, dict):
            dto.extraValue = extraValue
        key = dto.key + dto.uid
        return self.set(key, dto.parseToSave(), False)

    def update(self, key, subkey, value, isPrivate=False, extraValue=None):
        # type: (str, str, any, bool, dict) -> None
        """
        更新 key 对应数据中的 subkey 对应的数据
        key: 标识符。如果没有，则自动添加
        subkey: key 对应数据中的子键。如果没有，则自动添加
        value: 更新的数据
        isPrivate: 是否为本地玩家的私有数据
        extraValue: 额外的字典值，用于在事件回调中传递自定义的额外数据。此数据不会持久化保存
        备注：当你用 key 存储了以下格式的数据时：

        ```python
        {
            "a": 1,
            "b": 1
        }
        ```

        当 subkey 为 "a"，value 为 2 时，key 对应的数据会被更新为以下格式：

        ```python
        {
            "a": 2,
            "b": 1
        }
        ```

        如果 key 对应的数据过多，且需要频繁的更新 subkey 对应的数据，建议在业务层面将 subkey 提升为 key，以提高效率
        """
        dto = self._get(key, self.getUID() if isPrivate else '')
        dto.value[subkey] = value
        dto.operation = DBDTO.UPDATE
        dto.subkey = subkey
        if isinstance(extraValue, dict):
            dto.extraValue = extraValue
        self._pushAndSendDTO(dto)

    def select(self, key, isPrivate=False):
        # type: (str, bool) -> dict
        """
        查询 key 对应的数据
        key: 标识符
        isPrivate: 是否为本地玩家的私有数据
        备注：数据不存在时会返回空字典：{}
        """
        dto = self._get(key, self.getUID() if isPrivate else '')
        dto.operation = DBDTO.SELECT
        return dto.value

    def subscribe(self, preKey, clearPrivateKeys=None, clearPublicKeys=None, clearAfterFunc=None):
        # type: (str, 'list | None', 'list | None', 'None | callable') -> None
        """
        客户端订阅数据
        preKey: 订阅的 key 的前缀
        clearPrivateKeys: 当服务端无私有数据时，要清空的私有静态 key（私有 key 的末尾会自动拼接 uid，无需显式拼接）
        clearPublicKeys: 当服务端无共享数据时，要清空的共享静态 key
        clearAfterFunc: 清空私有静态 key 后客户端调用的函数，可用做数据初始化。clearAfterFunc 会传入一个 set 类型的参数 convertSet，存储所有已进行过数据转换的 key（末尾不加 uid），clearAfterFunc 函数可以根据此参数决定哪些 key 的数据被初始化。
        备注：订阅后，客户端会在 OnLocalPlayerStopLoading 事件触发后，将本地玩家的 UID 发送至服务端，以获取玩家私有数据
        订阅的数据必须为使用 insert、delete、update 方法保存的数据，否则将会引发错误
        推荐在客户端系统调用 __init__ 方法时进行订阅
        """
        self._subscribe = preKey
        self._clearPrivateKeys = list(clearPrivateKeys) if clearPrivateKeys else None
        self._clearPublicKeys = list(clearPublicKeys) if clearPublicKeys else None
        self._clearAfterFunc = clearAfterFunc

    # noinspection PyMethodMayBeStatic
    def _subscribeConvertHook(self, key, value, uid=''):
        # type: ('ClientDB', str, any, str) -> '(DBDTO | None)'
        """
        默认的订阅数据钩子函数
        """
        if isinstance(value, dict):
            return DBDTO(key, value, 0, uid)
        return None

    def subscribeConvert(self, preKey, clearPrivateKeys=None, clearPublicKeys=None, clearAfterFunc=None, hook=_subscribeConvertHook, hookKeys=None):
        """
        客户端订阅数据并进行数据格式转换（针对仅保存在客户端的私有数据，希望也保存在服务端并保持同步）
        适用于将已上线的未使用此框架处理的数据，纳入此框架的管理
        preKey: 订阅的 key 的前缀
        clearPrivateKeys: 当服务端无私有数据时，要清空的私有静态 key（私有 key 的末尾会自动拼接 uid，无需显式拼接）
        clearPublicKeys: 当服务端无共享数据时，要清空的共享静态 key
        clearAfterFunc: 清空共享静态 key 后客户端调用的函数，可用做数据初始化
        hook: 进行数据格式转换时使用的钩子函数
        hookKeys: 需要使用 hook 函数转换的 key，一般情况下与 clearPrivateKeys 的值相同
        备注：订阅后，框架会在玩家刚进入存档，收到框架内由服务端发来的清空数据请求时，调用 hook 函数对 hookKeys 对应的数据进行转换，并进行双端同步
        推荐在客户端系统调用 __init__ 方法时进行订阅
        """
        self.subscribe(preKey, clearPrivateKeys, clearPublicKeys, clearAfterFunc)
        self._hook = hook
        self._hookKeys = list(hookKeys)

    def getUID(self):
        # type: () -> str
        """
        获取本地用户的 UID
        """
        if self.uid and self.uid != '0':
            return self.uid

        uid = clientApi.GetEngineCompFactory().CreatePlayer(clientApi.GetLocalPlayerId()).getUid()
        if uid:
            self.uid = str(uid)
        else:
            self.uid = '0'       # 离线情况下的用于测试的 UID
        return self.uid

    def _onLocalPlayerStopLoading(self, event):
        """
        触发时机：玩家进入存档，出生点地形加载完成时触发。该事件触发时可以进行切换维度的操作。
        """
        playerId = event['playerId']
        if playerId == clientApi.GetLocalPlayerId():
            uid = self.getUID()
            if self._subscribe:
                NotifyToServer("_receiveClientUIDDBMessage", {
                    'playerId': playerId,
                    'uid': str(uid),
                    '_subscribe': self._subscribe
                })


clientDB = ClientDB()


def _sendDBMessage(key):
    # type: (str) -> None
    """
    从消息队列中取数据发送给服务端
    """
    # 取消超时定时器
    if key in clientDB.timerDict and clientDB.timerDict[key]:
        clientDB.cancelTimer(clientDB.timerDict[key])
        del clientDB.timerDict[key]

    dto = MessageQueue.get(key)
    if dto:
        dtoDict = dto.parseToDict()
        dtoDict['playerId'] = clientApi.GetLocalPlayerId()
        NotifyToServer(
            '_receiveClientDBMessage',
            dtoDict
        )
        # 启动超时定时器，当请求超时时，尝试重新发送
        clientDB.timerDict[key] = clientDB.addTimer(60.0, _sendDBMessage, key)


# noinspection PyProtectedMember
@AllowNotify
def _receiveServerDBMessage(event):
    """
    接收从客户端发到服务端的数据更新回调（从服务端发起的更新不调用此函数）
    """
    responseDTO = ResponseDTO.parseToObject(event)
    if responseDTO.playerId != clientApi.GetLocalPlayerId():
        # 如果不是当前玩家发送的请求回调，则调用另一个函数
        _receiveFromServerDBMessage(event)
        return

    newDTO = responseDTO.dto
    oldDTO = MessageQueue.get(newDTO.key)

    # 请求 id 不相等，说明是超时重发，发多了的，直接忽略
    if oldDTO and oldDTO.requestId != newDTO.requestId:
        return

    MessageQueue.pop(newDTO.key)

    if responseDTO.result:
        # 服务端更新成功，客户端保存
        clientDB._set(newDTO)
        if oldDTO and oldDTO.extraValue.get(PRIVATE_CONVERT_LOCK_KEY, False):
            clientDB._privateConvertLockWaitKeys.discard(newDTO.key)
            if clientDB._privateConvertLockKey and not clientDB._privateConvertLockWaitKeys:
                clientDB.set(clientDB._privateConvertLockKey, {'lock': True}, False)
                clientDB._privateConvertLockKey = ''
                logger.info("客户端旧数据迁移完成, 命名空间: %s", MOD_NAMESPACE)
    elif oldDTO:
        # 服务端更新失败，客户端根据操作类型进行合并
        oldDTO.mergeDTO(newDTO)
        # 合并后重发请求（放入队首，避免操作顺序问题）
        MessageQueue.pushFront(oldDTO)

    # 继续从队列中取数据发送
    _sendDBMessage(newDTO.key)


# noinspection PyProtectedMember
@AllowNotify
def _receiveFromServerDBMessage(event):
    """
    接收从服务端发起的更新
    """
    responseDTO = ResponseDTO.parseToObject(event)

    # 服务端更新成功，客户端直接存储，服务端更新失败则客户端直接丢弃
    if responseDTO.result:
        clientDB._set(responseDTO.dto)


# noinspection PyProtectedMember
@AllowNotify
def _receiveFromServerBatchDBMessage(event):
    """
    接收从服务端发起的批量更新（玩家刚进入存档时，服务端会调用）
    """
    responseBatchDTO = ResponseBatchDTO.parseToObject(event)

    if responseBatchDTO.result:
        for dto in responseBatchDTO.batch:
            clientDB._set(dto)
            logger.info("客户端收到同步数据 key: %s", dto.key + dto.uid)


# noinspection PyProtectedMember
@AllowNotify
def _receiveFromServerEmptyDBMessage(event):
    """
    接收从服务端发起的空数据更新（玩家刚进入存档时，服务端会调用）
    """
    isPrivate = event['isPrivate']

    # 进行了私有数据迁移的 key
    convertSet = set()

    # 标记已进行过私有数据迁移的文件 key
    lockKey = MOD_NAMESPACE + '_' + clientDB._subscribe + '_db_private_lock'
    lockDict = clientDB.get(lockKey, False)

    # 私有数据进行迁移，纳入框架管理
    if isPrivate and clientDB._hookKeys and (not lockDict):
        uid = clientDB.getUID()
        for key in clientDB._hookKeys:
            oldDict = clientDB.get(key, False)
            if oldDict:
                dbDTO = clientDB._hook(clientDB, key, oldDict, uid)
                if dbDTO:
                    clientDB.insert(dbDTO.key, dbDTO.value, True, {PRIVATE_CONVERT_LOCK_KEY: True})
                    convertSet.add(dbDTO.key)
                    logger.info("客户端数据迁移，纳入框架管理 key: %s", dbDTO.key + dbDTO.uid)

        # 等迁移数据被服务端确认并回写客户端后，再打标记，避免中途退出导致旧数据丢失
        if convertSet:
            clientDB._privateConvertLockKey = lockKey
            clientDB._privateConvertLockWaitKeys = set(convertSet)

    # 清空静态 key
    keys = clientDB._clearPrivateKeys if isPrivate else clientDB._clearPublicKeys
    if keys:
        isClear = False
        for key in keys:
            if key not in convertSet:
                clientDB._syncDelete(key, isPrivate)
                logger.info("客户端收到同步数据, 清空数据 key: %s", (key + clientDB.getUID()) if isPrivate else key)
                isClear = True

        # 当有私有数据被清空时，客户端可以通过传入的函数自行初始化数据
        if isClear and isPrivate and callable(clientDB._clearAfterFunc):
            clientDB._clearAfterFunc(convertSet)
            logger.info("客户端执行 clearAfterFunc 完毕. 命名空间: %s", MOD_NAMESPACE)

        # 释放内存
        clientDB._clearPrivateKeys = None
        clientDB._clearPublicKeys = None
