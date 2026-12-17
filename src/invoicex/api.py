from functools import lru_cache
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, UploadFile

from invoicex.errors import FileTooLargeError, LLMError, RefusalError, UnsupportedFileError
from invoicex.extract import MAX_FILE_BYTES, InvoiceExtractor
from invoicex.schema import ExtractionResult

app = FastAPI(title="invoice-extractor", version="0.1.0")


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
    # Read one byte past the limit: enough to know it's too big without buffering it all.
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
