import asyncio

from nexusmarkets import net


def test_app_requests_go_before_background(monkeypatch):
    order = []

    class R:
        status_code = 200

    class C:
        @staticmethod
        async def get(url, **kw):
            order.append(url.rsplit("/", 1)[1])
            return R()
    monkeypatch.setattr(net, "client", lambda: C())
    monkeypatch.setitem(net.MIN_GAP, "x.test", 0.1)

    async def low(i):
        net.LOW.set(True)
        await net.get(f"https://x.test/low{i}")

    async def high(i):
        await asyncio.sleep(0.02)
        await net.get(f"https://x.test/high{i}")

    async def main():
        await asyncio.gather(*[low(i) for i in range(5)], high(0), high(1))
    asyncio.run(main())
    assert order.index("high1") < order.index("low3")
