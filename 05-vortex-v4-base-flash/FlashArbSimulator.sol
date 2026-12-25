// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title FlashArbSimulator — REFERÊNCIA EDUCACIONAL / SIMULAÇÃO
/// @notice Estrutura real de um receiver de flash loan da Aave V3 para
///         arbitragem atômica entre duas DEXs, com trava de lucro mínimo
///         que reverte a transação inteira se o preço mudar antes da
///         inclusão. NÃO há script de deploy com chave neste pacote.
///         Uso pretendido: fork local da Base com Anvil/Foundry, em modo
///         de simulação (eth_call / testes), nunca com fundos reais sem
///         auditoria própria.
///
/// Endereços da Base (chain 8453), confirmados on-chain na criação do
/// pacote Vortex v4:
///   Aave V3 Pool: 0xA238Dd80C259a72e81d7e4664a9801593F98d1c5
///     (FLASHLOAN_PREMIUM_TOTAL = 5 bps, lido via eth_call)
///   WETH: 0x4200000000000000000000000000000000000006
///   USDC: 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913

interface IERC20 {
    function balanceOf(address account) external view returns (uint256);
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address to, uint256 amount) external returns (bool);
}

interface IAavePool {
    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 referralCode
    ) external;
}

/// @notice Interface mínima de roteador estilo Uniswap V2 / Aerodrome.
///         Em produção, cada DEX tem sua interface própria (Uniswap V3 usa
///         exactInputSingle, Aerodrome usa swapExactTokensForTokens com
///         rotas stable/volatile). Aqui fica a forma genérica para leitura.
interface ISwapRouter {
    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory amounts);
}

contract FlashArbSimulator {
    IAavePool public immutable aavePool;
    address public immutable owner;

    struct ArbParams {
        address asset;        // ativo do flash loan (ex.: USDC)
        address quoteToken;   // ativo intermediário (ex.: WETH)
        address routerA;      // DEX onde compra o quote
        address routerB;      // DEX onde vende o quote de volta
        uint256 minAmountOutA; // slippage máximo aceito na pernada A
        uint256 minAmountOutB; // slippage máximo aceito na pernada B
        uint256 minProfit;     // lucro mínimo no ativo, após devolver tudo
    }

    event ArbExecuted(
        address indexed asset,
        uint256 principal,
        uint256 premium,
        uint256 profit
    );

    error OnlyAavePool();
    error OnlyOwner();
    error ProfitBelowMinimum(uint256 profit, uint256 minProfit);
    error InsufficientBalanceToRepay();

    constructor(address _aavePool) {
        aavePool = IAavePool(_aavePool);
        owner = msg.sender;
    }

    /// @notice Ponto de entrada (em fork local / simulação): pede o flash
    ///         loan à Aave; a lógica roda em executeOperation, atomicamente.
    function requestFlashArb(uint256 amount, ArbParams calldata params)
        external
    {
        if (msg.sender != owner) revert OnlyOwner();
        aavePool.flashLoanSimple(
            address(this),
            params.asset,
            amount,
            abi.encode(params),
            0
        );
    }

    /// @notice Callback da Aave V3. Se qualquer trava falhar, a transação
    ///         inteira reverte: nenhum swap parcial sobrevive e o flash
    ///         loan não é devido. É essa atomicidade que o shadow simula.
    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata params
    ) external returns (bool) {
        if (msg.sender != address(aavePool)) revert OnlyAavePool();
        if (initiator != address(this)) revert OnlyOwner();
        ArbParams memory arb = abi.decode(params, (ArbParams));
        require(arb.asset == asset, "asset mismatch");

        uint256 balanceBefore = IERC20(asset).balanceOf(address(this));

        // Pernada A: asset -> quote na DEX A.
        IERC20(asset).approve(arb.routerA, amount);
        address[] memory pathA = new address[](2);
        pathA[0] = asset;
        pathA[1] = arb.quoteToken;
        uint256[] memory amountsA = ISwapRouter(arb.routerA)
            .swapExactTokensForTokens(
                amount,
                arb.minAmountOutA,
                pathA,
                address(this),
                block.timestamp
            );
        uint256 quoteReceived = amountsA[amountsA.length - 1];

        // Pernada B: quote -> asset na DEX B.
        IERC20(arb.quoteToken).approve(arb.routerB, quoteReceived);
        address[] memory pathB = new address[](2);
        pathB[0] = arb.quoteToken;
        pathB[1] = asset;
        uint256[] memory amountsB = ISwapRouter(arb.routerB)
            .swapExactTokensForTokens(
                quoteReceived,
                arb.minAmountOutB,
                pathB,
                address(this),
                block.timestamp
            );
        uint256 finalAmount = amountsB[amountsB.length - 1];

        // Devolução: principal + premium (5 bps na Aave V3 Base).
        uint256 amountOwed = amount + premium;
        uint256 balanceAfter = IERC20(asset).balanceOf(address(this));
        if (balanceAfter < amountOwed) revert InsufficientBalanceToRepay();

        // Trava central: lucro líquido (após devolver tudo, sem contar o
        // saldo pré-existente) precisa atingir o mínimo, senão reverte.
        // Nota: gas L2 + L1 data fee são pagos pelo remetente fora daqui;
        // minProfit deve ser calibrado para cobri-los (o shadow calcula).
        // balanceBefore é o saldo próprio prévio; o lucro da operação é o
        // que a pernada B devolveu acima do total devido à Aave.
        require(balanceAfter >= balanceBefore, "balance decreased");
        uint256 profit = finalAmount > amountOwed
            ? finalAmount - amountOwed
            : 0;
        if (profit < arb.minProfit) {
            revert ProfitBelowMinimum(profit, arb.minProfit);
        }

        IERC20(asset).approve(address(aavePool), amountOwed);
        emit ArbExecuted(asset, amount, premium, profit);
        return true;
    }
}
