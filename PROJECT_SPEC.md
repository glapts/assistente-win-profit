# Especificação do Projeto de Trading - Profit Pro Integration

## 1. Visão Geral
Sistema de trading algorítmico focado em ativos de Futuros e À Vista (B3).
Atualmente utiliza integração via DDE/Excel. A meta é migrar para integração nativa via DLL do Profit Pro.

## 2. Ativos Monitorados
- **Indices:** DI1F29, DI1F31, WDOFUT, WDOZ26, WINFUT, WINZ26
- **Ações:** ITUB4, PETR4, VALE3, WSPZ26

## 3. Módulos Existentes (Não Modificar Lógica Interna)

### Módulo: `scalperglaucio`
- **Descrição:** Estratégia de Scalping de alta frequência.
- **Regras de Entrada:**
  - Compra: Quando o preço cruza acima da média móvel X com volume Y.
  - Venda: Quando o preço cruza abaixo da média móvel X com volume Y.
  - *Nota: Não alterar os valores de X e Y nesta fase, apenas garantir que os dados de entrada sejam precisos.*
- **Gestão de Risco:**
  - Stop Loss fixo de Z pontos.
  - Take Profit de W pontos.
- **Comportamento Atual:** Aguarda dados do Excel/DDE. Deverá aguardar dados da DLL.

### Módulo: `GerenciadorDeOrdens`
- Responsável por enviar ordens manuais ou automáticas para o Profit Pro.
- Deve continuar funcionando com os sinais gerados pelo `scalperglaucio`.

## 4. Configurações do Profit Pro (Fonte de Dados)
A janela de cotações do Profit Pro está configurada com:
- [x] Exportar Microsoft Excel
- [x] Ativar transferência de dados
- [x] Copiar o título de cada coluna
- [x] Exibir Valor do Pregão Anterior

**Objetivo:** Substituir a leitura dessas colunas do Excel pela leitura direta da memória da DLL.

## 5. Requisitos Técnicos da Nova Integração (DLL)
- Usar `ctypes` para chamar funções da `profit.dll`.
- Funções necessárias:
  - `GetLastPrice(ticker)`
  - `GetBid(ticker)`
  - `GetAsk(ticker)`
  - `GetVolume(ticker)`
- Tratamento de erros: Se a DLL não responder, logar erro e tentar reconectar após 5 segundos.

## 6. Objetivos de Assertividade
- Reduzir falsos sinais causados por atraso de dados do Excel.
- Filtrar operações quando o spread (diferença entre Bid e Ask) for muito amplo.
- Validar volume antes de confirmar o sinal de entrada.