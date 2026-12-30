from functools import lru_cache
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from invoicex.errors import FileTooLargeError, LLMError, RefusalError, UnsupportedFileError
from invoicex.extract import MAX_FILE_BYTES, InvoiceExtractor
from invoicex.schema import ExtractionResult

# A form is a little bigger than the file in it. With a megabyte to spare, a file just over the
# limit still gets the error that names it.
MAX_BODY_BYTES = MAX_FILE_BYTES + 1024 * 1024


class BodyLimit:
    """Refuse a request body over `max_bytes` without reading the rest of it.

    A form is written to a temporary file as it arrives, before `extract` can look at its
    size, so without this one upload could fill the disk.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # startup and shutdown
            await self.app(scope, receive, send)
            return
        detail = f"the upload is over the limit of {MAX_FILE_BYTES // 2**20} MB"
        length = Headers(scope=scope).get("content-length", "")
        if length.isdecimal() and int(length) > self.max_bytes:
            response = JSONResponse({"detail": detail}, status_code=413)
            await response(scope, receive, send)
            return

        received = 0

        async def counted() -> Message:  # a chunked body doesn't say how long it is
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.max_bytes:
                raise HTTPException(status_code=413, detail=detail)
            return message

        await self.app(scope, counted, send)


app = FastAPI(title="invoice-extractor", version="0.1.0")
app.add_middleware(BodyLimit, max_bytes=MAX_BODY_BYTES)


@lru_cache
def get_extractor() -> InvoiceExtractor:
    return InvoiceExtractor()


@app.get("/health")
def health(extractor: Annotated[InvoiceExtractor, Depends(get_extractor)]) -> dict[str, str]:
    return {"status": "ok", "model": extractor.settings.model}


# A plain `def` so FastAPI runs it in a worker thread; the API call blocks for seconds.
@app.post("/extract")
def extract(
    file: UploadFile, extractor: Annotated[InvoiceExtractor, Depends(get_extractor)]
) -> ExtractionResult:
    # One byte past the limit is enough to know that it's too big.
    data = file.file.read(MAX_FILE_BYTES + 1)
    try:
        return extractor.extract(data, file.filename or "upload")
    except FileTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UnsupportedFileError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    except RefusalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LLMError as exc:
        status = 503 if exc.status_code == 429 else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc
