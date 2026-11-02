"""ContentBlock 契约校验测试(hub 20261102-1612):自创结构拦截+模板回填。"""

from agentplatform.core.agent.block_contracts import contract_violation, widget_contracts


class TestContractDerivation:
    def test_contracts_cover_catalog(self):
        contracts = widget_contracts()
        assert "waterfall" in contracts and "metric_stat" in contracts
        keys, snippet = contracts["waterfall"]
        assert "spans" in keys
        assert "spans" in snippet

    def test_cached(self):
        assert widget_contracts() is widget_contracts()


class TestViolation:
    def test_invented_structure_blocked(self):
        """fintech 实测案例:waterfall 用 items/steps 自创结构 → 拦截+模板。"""
        msg = contract_violation(
            {"type": "waterfall", "data": {"items": [], "steps": []}}
        )
        assert msg is not None
        assert "waterfall" in msg and "spans" in msg and "python" not in msg

    def test_metric_stat_metrics_array_blocked(self):
        msg = contract_violation({"type": "metric_stat", "data": {"metrics": [{"v": 1}]}})
        assert msg is not None and "label" in msg

    def test_official_keys_pass(self):
        assert (
            contract_violation(
                {"type": "waterfall", "data": {"title": "t", "spans": [{"id": "s"}]}}
            )
            is None
        )

    def test_partial_official_key_passes(self):
        """宽松原则:命中任一官方键即放行(容忍创造性扩展)。"""
        assert contract_violation({"type": "metric_stat", "data": {"label": "放款量"}}) is None

    def test_unknown_type_passes(self):
        """目录外类型(可能是插件自定义控件)不拦截。"""
        assert contract_violation({"type": "my_custom_widget", "data": {"x": 1}}) is None

    def test_non_dict_data_passes(self):
        assert contract_violation({"type": "waterfall", "data": "oops"}) is None

    def test_empty_data_blocked_for_known_type(self):
        assert contract_violation({"type": "waterfall", "data": {}}) is not None
