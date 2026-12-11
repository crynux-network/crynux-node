from aiohttp import web
from web3.providers.eth_tester import AsyncEthereumTesterProvider

from crynux_server.contracts.w3_pool import W3Pool


async def test_pool_signs_transactions_with_the_configured_node_account():
    provider = AsyncEthereumTesterProvider()
    private_key = provider.ethereum_tester.backend.account_keys[0]
    pool = W3Pool(privkey=private_key.to_hex(), provider=provider)

    try:
        async with await pool.get() as w3:
            recipient = (await w3.eth.accounts)[1]
            balance = await w3.eth.get_balance(recipient)
            tx_hash = await w3.eth.send_transaction(
                {"from": pool.account, "to": recipient, "value": 1}
            )
            receipt = await w3.eth.wait_for_transaction_receipt(tx_hash)

            assert receipt["status"] == 1
            assert receipt["from"] == pool.account
            assert await w3.eth.get_balance(recipient) == balance + 1
    finally:
        await pool.close()


async def test_pool_reads_rpc_over_http(unused_tcp_port):
    async def http_rpc(request):
        payload = await request.json()
        assert payload["method"] == "eth_blockNumber"
        return web.json_response({"jsonrpc": "2.0", "id": payload["id"], "result": "0x2a"})

    app = web.Application()
    app.router.add_post("/", http_rpc)
    runner = web.AppRunner(app)
    await runner.setup()
    pool = W3Pool(
        privkey=(1).to_bytes(32).hex(),
        provider_path=f"http://127.0.0.1:{unused_tcp_port}",
    )

    try:
        await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
        async with await pool.get() as w3:
            assert await w3.eth.get_block_number() == 42
    finally:
        await pool.close()
        await runner.cleanup()
