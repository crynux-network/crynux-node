from typing import Any

from limiter import get_limiter, limit
from web3.middleware import Web3Middleware
from web3.types import RPCEndpoint, RPCResponse


async def async_construct_rate_limit_middleware(rps: int):
    limiter = get_limiter(rate=rps, capacity=rps // 2)
    limit_eth_call = limit(limiter=limiter)

    class RateLimitMiddleware(Web3Middleware):
        async def async_wrap_make_request(self, make_request):
            async def middleware(method: RPCEndpoint, params: Any) -> RPCResponse:
                async with limit_eth_call:
                    return await make_request(method, params)

            return middleware

    return RateLimitMiddleware
