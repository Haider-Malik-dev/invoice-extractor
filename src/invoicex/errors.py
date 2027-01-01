class ExtractionError(Exception):
    """Base class for anything that stops a single document from being extracted."""


class InputError(ExtractionError):
    pass


class FileTooLargeError(InputError):
    pass


class UnsupportedFileError(InputError):
    pass


class LLMError(ExtractionError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class BatchStoppedError(ExtractionError):
    """The rest of a batch was left undone, because every file would have failed the same way."""


class RefusalError(LLMError):
    def __init__(self, category: str | None, explanation: str | None) -> None:
        detail = explanation or "no explanation given"
        super().__init__(
            f"model declined to process the document ({category or 'unspecified'}): {detail}"
        )
        self.category = category
        self.explanation = explanation
