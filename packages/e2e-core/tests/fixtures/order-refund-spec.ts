export const FULL_SPEC_YAML = `afterEach:
  - order.cleanup: {}

cases:
  - case_id: ORDER-REFUND-UI
    name: Order refund full flow with API seed and deterministic backend assert
    tags: ["@P0", "@refund"]
    kind: web_ui
    ac_ids: ["AC-REFUND-001"]
    steps:
      - order.create:
          amount: 19900
      - order.openDetail: {}
      - order.uiRefund: {}
      - order.assertStatus:
          expectedStatus: REFUNDED
          expectedRefundAmount: 19900

  - case_id: ORDER-API-ONLY
    name: Pure API order creation and status check
    tags: ["@api"]
    kind: api_flow
    ac_ids: ["AC-ORDER-API-001"]
    steps:
      - order.create:
          amount: 5000
      - order.assertStatus:
          expectedStatus: PAID
          expectedRefundAmount: 0

  - case_id: PAYMENT-SENSITIVE
    name: Sensitive payment page disables video recording
    tags: ["@sensitive"]
    kind: web_ui
    sensitive: true
    steps:
      - debug.openSensitive: {}

  - case_id: BROKEN-EVIDENCE
    name: Broken page captures failure screenshot and redacted meta before teardown
    tags: ["@failure"]
    kind: web_ui
    steps:
      - debug.openBroken: {}

  - case_id: FLAKY-RETRY
    name: Flaky case passes on attempt 2 without overwriting attempt 1 artifacts
    tags: ["@retry"]
    kind: web_ui
    retry: 1
    steps:
      - debug.callFlaky: {}
`;
