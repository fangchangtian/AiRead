from uuid import UUID


def thread_key(namespace: str, session_id: UUID) -> str:
    return f"{namespace}:{session_id}"
