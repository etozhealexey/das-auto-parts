"""Порядок состояний платежа для сверки ответов банка и уведомлений."""

# Уведомления приходят повторно и в произвольном порядке. Завершённая оплата
# имеет приоритет перед сообщениями о 3DS, отказе и ранее открытой форме.
RESUMABLE = {"NEW", "FORM_SHOWED"}
DECLINED = {"REJECTED", "CANCELED", "ATTEMPTS_EXPIRED", "DEADLINE_EXPIRED", "AUTH_FAIL"}
PROCESSING = {"PREAUTHORIZING", "AUTHORIZING", "3DS_CHECKING", "3DS_CHECKED", "PAY_CHECKING"}
REVERSING = {"REVERSING", "PARTIAL_REVERSED", "REVERSED"}
REFUNDING = {"ASYNC_REFUNDING", "REFUNDING", "PARTIAL_REFUNDED", "REFUNDED"}
SETTLED = {"CONFIRMED"} | REVERSING | REFUNDING
_STAGES = (
    {"NEW"},
    {"FORM_SHOWED"},
    PROCESSING,
    {"AUTHORIZED"},
    {"CONFIRMING", "CONFIRM_CHECKING"},
    DECLINED,
    {"CONFIRMED"},
    {"REVERSING"},
    {"PARTIAL_REVERSED"},
    {"REVERSED"},
    {"REFUNDING", "ASYNC_REFUNDING"},
    {"PARTIAL_REFUNDED"},
    {"REFUNDED"},
)
RANK = {status: index for index, stage in enumerate(_STAGES) for status in stage}
