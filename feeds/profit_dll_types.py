"""
feeds/profit_dll_types.py
========================================================================================
Estruturas ctypes, enums, códigos de erro e tipos de callback oficiais da Nelogica
ProfitDLL (conforme Manual - ProfitDLL pt_br.pdf e SDK Python).
========================================================================================
"""

from ctypes import (
    POINTER,
    Structure,
    WINFUNCTYPE,
    c_double,
    c_int,
    c_int32,
    c_int64,
    c_longlong,
    c_size_t,
    c_ubyte,
    c_uint,
    c_void_p,
    c_wchar_p,
    c_ushort,
)
from enum import IntEnum


# Códigos de retorno oficiais da ProfitDLL
NL_OK = 0x00000000
NL_INTERNAL_ERROR = -2147483647
NL_NOT_INITIALIZED = NL_INTERNAL_ERROR + 1
NL_INVALID_ARGS = NL_NOT_INITIALIZED + 1
NL_WAITING_SERVER = NL_INVALID_ARGS + 1
NL_NO_LOGIN = NL_WAITING_SERVER + 1
NL_NO_LICENSE = NL_NO_LOGIN + 1
NL_PASSWORD_HASH_SHA1 = NL_NO_LICENSE + 1
NL_PASSWORD_HASH_MD5 = NL_PASSWORD_HASH_SHA1 + 1
NL_OUT_OF_RANGE = NL_PASSWORD_HASH_MD5 + 1
NL_MARKET_ONLY = NL_OUT_OF_RANGE + 1
NL_NO_POSITION = NL_MARKET_ONLY + 1
NL_NOT_FOUND = NL_NO_POSITION + 1
NL_VERSION_NOT_SUPPORTED = NL_NOT_FOUND + 1
NL_OCO_NO_RULES = NL_VERSION_NOT_SUPPORTED + 1
NL_EXCHANGE_UNKNOWN = NL_OCO_NO_RULES + 1
NL_NO_OCO_DEFINED = NL_EXCHANGE_UNKNOWN + 1
NL_INVALID_SERIE = NL_NO_OCO_DEFINED + 1
NL_LICENSE_NOT_ALLOWED = NL_INVALID_SERIE + 1
NL_NOT_HARD_LOGOUT = NL_LICENSE_NOT_ALLOWED + 1
NL_SERIE_NO_HISTORY = NL_NOT_HARD_LOGOUT + 1
NL_ASSET_NO_DATA = NL_SERIE_NO_HISTORY + 1
NL_SERIE_NO_DATA = NL_ASSET_NO_DATA + 1
NL_HAS_STRATEGY_RUNNING = NL_SERIE_NO_DATA + 1
NL_SERIE_NO_MORE_HISTORY = NL_HAS_STRATEGY_RUNNING + 1
NL_SERIE_MAX_COUNT = NL_SERIE_NO_MORE_HISTORY + 1
NL_DUPLICATE_RESOURCE = NL_SERIE_MAX_COUNT + 1
NL_UNSIGNED_CONTRACT = NL_DUPLICATE_RESOURCE + 1
NL_NO_PASSWORD = NL_UNSIGNED_CONTRACT + 1
NL_NO_USER = NL_NO_PASSWORD + 1
NL_FILE_ALREADY_EXISTS = NL_NO_USER + 1
NL_INVALID_TICKER = NL_FILE_ALREADY_EXISTS + 1
NL_NOT_MASTER_ACCOUNT = NL_INVALID_TICKER + 1

NL_ERROR_NAMES = {
    NL_OK: "NL_OK",
    NL_INTERNAL_ERROR: "NL_INTERNAL_ERROR",
    NL_NOT_INITIALIZED: "NL_NOT_INITIALIZED",
    NL_INVALID_ARGS: "NL_INVALID_ARGS",
    NL_WAITING_SERVER: "NL_WAITING_SERVER",
    NL_NO_LOGIN: "NL_NO_LOGIN",
    NL_NO_LICENSE: "NL_NO_LICENSE",
    NL_PASSWORD_HASH_SHA1: "NL_PASSWORD_HASH_SHA1",
    NL_PASSWORD_HASH_MD5: "NL_PASSWORD_HASH_MD5",
    NL_OUT_OF_RANGE: "NL_OUT_OF_RANGE",
    NL_MARKET_ONLY: "NL_MARKET_ONLY",
    NL_NO_POSITION: "NL_NO_POSITION",
    NL_NOT_FOUND: "NL_NOT_FOUND",
    NL_VERSION_NOT_SUPPORTED: "NL_VERSION_NOT_SUPPORTED",
    NL_OCO_NO_RULES: "NL_OCO_NO_RULES",
    NL_EXCHANGE_UNKNOWN: "NL_EXCHANGE_UNKNOWN",
    NL_NO_OCO_DEFINED: "NL_NO_OCO_DEFINED",
    NL_INVALID_SERIE: "NL_INVALID_SERIE",
    NL_LICENSE_NOT_ALLOWED: "NL_LICENSE_NOT_ALLOWED",
    NL_NOT_HARD_LOGOUT: "NL_NOT_HARD_LOGOUT",
    NL_SERIE_NO_HISTORY: "NL_SERIE_NO_HISTORY",
    NL_ASSET_NO_DATA: "NL_ASSET_NO_DATA",
    NL_SERIE_NO_DATA: "NL_SERIE_NO_DATA",
    NL_HAS_STRATEGY_RUNNING: "NL_HAS_STRATEGY_RUNNING",
    NL_SERIE_NO_MORE_HISTORY: "NL_SERIE_NO_MORE_HISTORY",
    NL_SERIE_MAX_COUNT: "NL_SERIE_MAX_COUNT",
    NL_DUPLICATE_RESOURCE: "NL_DUPLICATE_RESOURCE",
    NL_UNSIGNED_CONTRACT: "NL_UNSIGNED_CONTRACT",
    NL_NO_PASSWORD: "NL_NO_PASSWORD",
    NL_NO_USER: "NL_NO_USER",
    NL_FILE_ALREADY_EXISTS: "NL_FILE_ALREADY_EXISTS",
    NL_INVALID_TICKER: "NL_INVALID_TICKER",
    NL_NOT_MASTER_ACCOUNT: "NL_NOT_MASTER_ACCOUNT",
}


def nresult_to_string(code: int) -> str:
    """Converte código numérico de retorno da ProfitDLL em nome legível."""
    return NL_ERROR_NAMES.get(code, str(code))


class TTradeType(IntEnum):
    """Tipo de negócio / agressão conforme ProfitDLL."""
    CrossTrade = 1
    AggressorBuyer = 2
    AggressorSeller = 3
    Auction = 4
    Surveillance = 5
    Expit = 6
    OptionExercise = 7
    OverTheCounter = 8
    DerivativeTerm = 9
    Index = 10
    BTC = 11
    OnBehalf = 12
    RLP = 13
    BBT = 14
    RFQ = 15
    MPT = 16
    TAC = 17
    TAA = 18
    Unknown = 32
    Update = 33
    Mid = 34
    OffExchange = 35


class TSystemHealthState(IntEnum):
    """Estado do watchdog interno da ProfitDLL (GetHealthStatus)."""
    Responsive = 0
    Frozen = 1


class SystemTime(Structure):
    _fields_ = [
        ("wYear", c_ushort),
        ("wMonth", c_ushort),
        ("wDayOfWeek", c_ushort),
        ("wDay", c_ushort),
        ("wHour", c_ushort),
        ("wMinute", c_ushort),
        ("wSecond", c_ushort),
        ("wMilliseconds", c_ushort),
    ]


class TAssetID(Structure):
    _fields_ = [
        ("ticker", c_wchar_p),
        ("bolsa", c_wchar_p),
        ("feed", c_int),
    ]


class TConnectorAssetIdentifier(Structure):
    _fields_ = [
        ("Version", c_ubyte),
        ("Ticker", c_wchar_p),
        ("Exchange", c_wchar_p),
        ("FeedType", c_ubyte),
    ]


class TConnectorAssetIdentifierSafe(Structure):
    _fields_ = [
        ("Version", c_ubyte),
        ("Ticker", c_void_p),
        ("Exchange", c_void_p),
        ("FeedType", c_ubyte),
    ]


class TConnectorTrade(Structure):
    _fields_ = [
        ("Version", c_ubyte),
        ("TradeDate", SystemTime),
        ("TradeNumber", c_uint),
        ("Price", c_double),
        ("Quantity", c_longlong),
        ("Volume", c_double),
        ("BuyAgent", c_int),
        ("SellAgent", c_int),
        ("TradeType", c_ubyte),
    ]


class TConnectorPriceGroup(Structure):
    _fields_ = [
        ("Version", c_ubyte),
        ("Price", c_double),
        ("Count", c_uint),
        ("Quantity", c_int64),
        ("PriceGroupFlags", c_uint),
    ]


# Flags de callback de histórico / trades
TC_IS_EDIT = 1
TC_LAST_PACKET = 2


# Definições WINFUNCTYPE para callbacks nativos da ProfitDLL (stdcall)
TStateCallback = WINFUNCTYPE(None, c_int32, c_int32)
THealthCallback = WINFUNCTYPE(None, c_int32)
TProgressCallback = WINFUNCTYPE(None, TAssetID, c_int)

TNewTradeCallback = WINFUNCTYPE(
    None,
    TAssetID,
    c_wchar_p,  # date
    c_uint,     # tradeNumber
    c_double,   # price
    c_double,   # vol
    c_int,      # qtd
    c_int,      # buyAgent
    c_int,      # sellAgent
    c_int,      # tradeType
    c_int,      # bIsEdit
)

TNewDailyCallback = WINFUNCTYPE(
    None,
    TAssetID,
    c_wchar_p,  # date
    c_double,   # sOpen
    c_double,   # sHigh
    c_double,   # sLow
    c_double,   # sClose
    c_double,   # sVol
    c_double,   # sAjuste
    c_double,   # sMaxLimit
    c_double,   # sMinLimit
    c_double,   # sVolBuyer
    c_double,   # sVolSeller
    c_int,      # nQtd
    c_int,      # nNegocios
    c_int,      # nContratosOpen
    c_int,      # nQtdBuyer
    c_int,      # nQtdSeller
    c_int,      # nNegBuyer
    c_int,      # nNegSeller
)

TTinyBookCallback = WINFUNCTYPE(
    None,
    TAssetID,
    c_double,   # price
    c_int,      # qtd
    c_int,      # side (0=Compra/Bid, 1=Venda/Ask)
)

TConnectorTradeCallback = WINFUNCTYPE(
    None,
    TConnectorAssetIdentifierSafe,
    c_size_t,   # pTrade (traduzir via TranslateTrade)
    c_uint,     # flags
)

TInvalidTickerCallback = WINFUNCTYPE(None, TConnectorAssetIdentifier)
TConnectorPriceDepthCallback = WINFUNCTYPE(
    None,
    TConnectorAssetIdentifier,
    c_ubyte,    # side (0=Buy, 1=Sell)
    c_int,      # position
    c_ubyte,    # updateType
)
