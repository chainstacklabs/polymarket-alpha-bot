"""Polymarket contract addresses and ABIs (V2-only post-2026-04-28 cutover)."""

# Polygon mainnet — Polymarket V2 contracts (pUSD collateral).
# Confirmed against Polymarket docs 2026-04-26. CollateralOnramp wraps USDC.e
# -> pUSD; CollateralOfframp unwraps. PUSD is a proxy; PUSD_IMPL is impl.
CONTRACTS = {
    "CTF": "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045",
    "CTF_EXCHANGE": "0xE111180000d2663C0091e4f400237545B87B996B",
    "NEG_RISK_CTF_EXCHANGE": "0xe2222d279d744050d28e00520010520000310F59",
    "NEG_RISK_ADAPTER": "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296",
    "PUSD": "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB",
    "PUSD_IMPL": "0x6bBCef9f7ef3B6C592c99e0f206a0DE94Ad0925f",
    "COLLATERAL_ONRAMP": "0x93070a847efEf7F70739046A929D47a521F5B8ee",
    "COLLATERAL_OFFRAMP": "0x2957922Eb93258b93368531d39fAcCA3B4dC5854",
    # Protocol V2 (Gamma version "v2"): outcome balances live on the
    # PositionManager (ERC-1155, same balanceOf signature as the CTF).
    "POSITION_MANAGER": "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF",
}

ERC20_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [
            {"name": "_owner", "type": "address"},
            {"name": "_spender", "type": "address"},
        ],
        "name": "allowance",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_spender", "type": "address"},
            {"name": "_value", "type": "uint256"},
        ],
        "name": "approve",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function",
    },
]

CTF_ABI = [
    {
        "constant": True,
        "inputs": [
            {"name": "_owner", "type": "address"},
            {"name": "_operator", "type": "address"},
        ],
        "name": "isApprovedForAll",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function",
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_operator", "type": "address"},
            {"name": "_approved", "type": "bool"},
        ],
        "name": "setApprovalForAll",
        "outputs": [],
        "type": "function",
    },
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "partition", "type": "uint256[]"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "splitPosition",
        "outputs": [],
        "type": "function",
    },
    {
        "inputs": [
            {"name": "_owner", "type": "address"},
            {"name": "_id", "type": "uint256"},
        ],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "partition", "type": "uint256[]"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "mergePositions",
        "outputs": [],
        "type": "function",
    },
]


# The SDK's approval set (0.20.x) omits the NegRiskAdapter, but the order book
# still requires the CTF approval for it before it accepts a SELL on a
# neg-risk market ("allowance is not enough -> spender: 0xd91E80cF…").
ERC1155_IS_APPROVED_ABI = [
    {
        "name": "isApprovedForAll",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "account", "type": "address"},
            {"name": "operator", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    }
]


def neg_risk_adapter_approved(w3, owner: str):
    """Whether `owner` approved the NegRiskAdapter for its CTF tokens; None if unknown."""
    from web3 import Web3

    try:
        ctf = w3.eth.contract(
            address=Web3.to_checksum_address(CONTRACTS["CTF"]),
            abi=ERC1155_IS_APPROVED_ABI,
        )
        return bool(
            ctf.functions.isApprovedForAll(
                Web3.to_checksum_address(owner),
                Web3.to_checksum_address(CONTRACTS["NEG_RISK_ADAPTER"]),
            ).call()
        )
    except Exception:
        return None
