"""内存版任务队列：给单元测试 / 没有 Redis 的本地环境用。

它只把消息收进一个 list，没有 worker 会来消费，所以调用它之后
job 会一直停在“排队中”。这正适合测试：

- 断言 service 投递的字段对不对（`queue.messages`）；
- 模拟投递失败（`queue.fail_next = True`），验证 service 会把 job/book
  标成 failed 并返回 503。
"""

from __future__ import annotations


class InMemoryIngestQueue:
    """把 enqueue 的参数原样记下来。"""

    def __init__(self) -> None:
        # 每条消息就是 worker 将来会从 Redis 里读到的那份 dict。
        self.messages: list[dict[str, str]] = []
        # 置为 True 后，下一次 enqueue 抛异常，用来测“投递失败”的补偿逻辑。
        self.fail_next = False

    async def start(self) -> None:
        """生命周期钩子，内存实现无事可做。"""
        return None

    async def aclose(self) -> None:
        """生命周期钩子，保留已收集的消息方便测试断言。"""
        return None

    async def enqueue(
        self,
        *,
        job_id: str,
        book_id: str,
        job_type: str,
        mode: str,
    ) -> None:
        """记录一条投递。

        和真实实现保持一致：失败必须抛异常，不能静默吞掉，
        否则 service 不会把 job 标成 failed。
        """
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("模拟队列故障（InMemoryIngestQueue.fail_next）")

        self.messages.append(
            {
                "job_id": job_id,
                "book_id": book_id,
                "job_type": job_type,
                "mode": mode,
            }
        )

    def drain(self) -> list[dict[str, str]]:
        """取出并清空已收集的消息，方便测试里逐条断言。"""
        messages = self.messages
        self.messages = []
        return messages
