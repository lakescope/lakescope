"""The log of the backend and the command, which never holds the answers of S3."""
import json
import logging
import os
import re
import threading
from itertools import chain
from typing import Optional
from urllib.parse import quote

EXPIRED = {"ExpiredToken", "ExpiredTokenException", "RequestExpired", "TokenRefreshRequired"}
REJECTED = {"InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken", "InvalidClientTokenId",
            "UnrecognizedClientException"}
DENIED = {"AccessDenied", "AccessDeniedException", "AllAccessDisabled"}

_RENEW = ("Get new ones, for example with aws sso login. If they are set as environment variables, change them and "
          "start LakeScope again.")


def _advice(code: str) -> str:
    """What the user can do about an error code of S3, or "" if that is not known."""
    if code in EXPIRED:
        return f" The AWS credentials have expired. {_RENEW}"
    if code in REJECTED:
        return f" AWS did not accept the credentials. {_RENEW}"
    if code in DENIED:
        return " The AWS credentials need s3:GetObject and s3:ListBucket on the bucket."
    return ""


# Shorter values are not secrets of AWS, and hiding a word such as "test" would garble the log
_MIN_SECRET_CHARS = 8
# The last one is an old name that boto3 still reads
_SECRET_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN")
# The newest sets of credentials, each hidden as a whole. Never changed, only replaced, so any thread can read it.
# Usually there are few, as sessions are kept and renew theirs after a long time. If they are renewed at every use,
# a request that goes on while this many newer sets arrive has credentials that are only left out in the known places:
# answers of S3 and headers that Python refuses
_MAX_SECRET_SETS = 100
_secrets: tuple[tuple[Optional[str], ...], ...] = ()
_secrets_lock = threading.Lock()


def hide(*secrets: Optional[str]) -> None:
    """Do not write this set of credentials to the log. Those in environment variables are always left out.

    Call it at every use: only the sets that were used last are kept.
    """
    global _secrets
    with _secrets_lock:
        _secrets = (*(known for known in _secrets if known != secrets), secrets)[-_MAX_SECRET_SETS:]


def _hide_secrets(text: str) -> str:
    in_environment = (os.getenv(name) or "" for name in _SECRET_VARIABLES)
    written = set()
    for secret in {*chain(*_secrets), *in_environment} - {None}:
        for value in {secret, secret.strip()}:  # some errors quote it without a line break at its end
            if len(value) >= _MIN_SECRET_CHARS:
                # Also as they are written in Python, in JSON and in a URL
                escaped = {value, repr(value)[1:-1], json.dumps(value)[1:-1]}
                written |= escaped | {e.replace("/", "\\/") for e in escaped} | {quote(value, safe="")}
    for value in sorted(written, key=len, reverse=True):  # the longest first, because one can hold another
        text = text.replace(value, "[hidden]")
    # Python quotes a header it refuses. It can hold credentials that LakeScope never sees, such as those of the
    # source_profile that boto3 gets a role with
    return re.sub(r"(Invalid header value )b['\"].*", r"\1[hidden]", text)


def _errors(record: logging.LogRecord) -> list[BaseException]:
    """The errors that the text of a record can quote, including the causes in a traceback."""
    args = record.args.values() if isinstance(record.args, dict) else record.args or ()
    waiting = [record.msg, *args, *(record.exc_info[1:2] if record.exc_info else ())]
    found: dict[int, BaseException] = {}
    while waiting:
        e = waiting.pop()
        if isinstance(e, BaseException) and id(e) not in found:
            found[id(e)] = e
            waiting += [e.__cause__, e.__context__, *getattr(e, "exceptions", ())]
    return list(found.values())


class LogFormatter(logging.Formatter):
    """Leaves out the answers of S3, which can hold the session token and the access key ID.

    delta-rs puts the whole answer into the text of its errors, and boto3 the message in it. Another S3 store or
    a proxy can answer in any format. Only the status and the error code are kept.
    """

    # An answer in the XML of S3, without its end if it was cut off
    _S3_ERROR = re.compile(r"<Error(?:\s[^>]*)?>.*?(?:</Error>|\Z)", re.DOTALL)
    _CODE = re.compile(r"<Code>(\w+)</Code>")
    # Where the text of a delta-rs error goes on with the answer
    _DELTA_ANSWER = re.compile(
        r"(?P<before>non-2xx status code.*?\b[1-5][0-9]{2}\b[^\n:<{]*|Got invalid [\w ]*response)(?P<answer>.*)",
        re.DOTALL)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        # The longest first, because one error can quote another
        for said, e in sorted(((str(e), e) for e in _errors(record)), key=lambda pair: -len(pair[0])):
            if said:
                text = text.replace(said, self._without_answer(e, said))
        return _hide_secrets(self._S3_ERROR.sub(lambda answer: self._summary(answer[0]), text))

    def _without_answer(self, e: BaseException, said: str) -> str:
        # Imported here, because it is slow and the command does not need it for --help or a wrong path
        from botocore.exceptions import (
            ClientError,
            CredentialRetrievalError,
            MetadataRetrievalError,
            TokenRetrievalError,
        )
        from botocore.parsers import ResponseParserError

        if isinstance(e, ClientError):
            code = str(e.response.get("Error", {}).get("Code", ""))
            if not re.fullmatch(r"[\w.]+", code):
                code = "unknown"
            return f"AWS answered {e.operation_name} with the error code {code}.{_advice(code)}"
        if isinstance(e, ResponseParserError):
            return "The answer of AWS is not valid [left out]"
        if isinstance(e, (CredentialRetrievalError, TokenRetrievalError, MetadataRetrievalError)):
            # Holds what a credential_process wrote, or the answer of a credentials service
            return f"The AWS credentials could not be retrieved ({type(e).__name__}) [details left out]"
        found = self._DELTA_ANSWER.search(said)
        if found is None or not found["answer"].strip():
            return said
        return f"{said[:found.start('answer')]} {self._summary(found['answer'])}"

    def _summary(self, answer: str) -> str:
        code = self._CODE.search(answer)
        if code is None:
            return "[answer of S3 left out]"
        return f"[answer of S3 left out, its error code is {code[1]}.{_advice(code[1])}]"


def configure(level: int) -> None:
    """Write the log to standard error. Does nothing if that was already set up, like logging.basicConfig."""
    handler = logging.StreamHandler()
    handler.setFormatter(LogFormatter("%(levelname)s  %(name)s  %(message)s"))
    logging.basicConfig(level=level, handlers=[handler])
