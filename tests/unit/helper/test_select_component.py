from detectmatelibrary.alert_aggregation.basic_concat import BasicConcatAggregation
from detectmatelibrary.detectors.random_detector import RandomDetector, RandomDetectorConfig
from detectmatelibrary.parsers.drain import DrainParser, DrainConfig

from detectmatelibrary import alert_aggregation, detectors, parsers

import detectmatelibrary.helper.select_component as selc
import pytest


class TestFindFromName:
    def test_get_configs(self):
        assert (comp := selc._find_component_from_type("drain_parser", "parsers")) is not None
        assert isinstance(comp(), DrainParser)

        assert (comp := selc._find_component_from_type("random_detector", "detectors")) is not None
        assert isinstance(comp(), RandomDetector)

        assert (comp := selc._find_component_from_type(
            "basic_concat_aggregator", "alert_aggregators"
        )) is not None
        assert isinstance(comp(), BasicConcatAggregation)

        assert selc._find_component_from_type("aux", "alert_aggregators") is None


class TestFindLazyComponents:
    @pytest.mark.parametrize(("method_type", "component_type", "module", "class_name"), [
        ("deeplog_detector", "detectors", detectors, "DeeplogDetector"),
        ("logbert_detector", "detectors", detectors, "LogBertDetector"),
        ("logbatcher_parser", "parsers", parsers, "LogBatcherParser"),
        ("AlertBERTAggregation", "alert_aggregators", alert_aggregation, "AlertBERTAggregation"),
    ])
    def test_lazy_component_is_found(self, method_type, component_type, module, class_name):
        component = selc._find_component_from_type(method_type, component_type)

        assert component is getattr(module, class_name)

    def test_loaded_lazy_component_is_not_instantiated_by_eager_search(self):
        assert parsers.LogBatcherParser  # cached into the module, needs an API key to build

        # MatcherParser sorts after LogBatcherParser in dir(parsers), so the search passes it.
        assert selc._find_component_from_type("matcher_parser", "parsers") is parsers.MatcherParser

    @pytest.mark.parametrize("module", [detectors, parsers, alert_aggregation])
    def test_lazy_method_types_match_the_config_defaults(self, module):
        for method_type, class_name in module.LAZY_METHOD_TYPES.items():
            assert getattr(module, f"{class_name}Config")().method_type == method_type


class TestPickComponets:
    def test_pick_lazy_component_from_dict(self):
        config = {
            "detectors": {
                "LogBertDetector": {"method_type": "logbert_detector", "auto_config": True}
            }
        }
        comp = selc.selectComponent(config=config, component_type="detectors")

        assert isinstance(comp, detectors.LogBertDetector)

    def test_unknown_method_type_raises(self):
        config = {"detectors": {"Aux": {"method_type": "aux"}}}

        with pytest.raises(ValueError, match="Unknown method type 'aux'"):
            selc.selectComponent(config=config, component_type="detectors")

    def test_pick_component_dict(self):
        config = {
            "detectors": {
                "RandomDetector": {"method_type": "random_detector"}
            }
        }
        comp = selc.selectComponent(
            name="RandomDetector", config=config, component_type="detectors"
        )

        assert isinstance(comp, RandomDetector)

    def test_pick_component_dict_no_name(self):
        config = {
            "detectors": {
                "RandomDetector": {"method_type": "random_detector"}
            }
        }
        comp = selc.selectComponent(config=config, component_type="detectors")

        assert isinstance(comp, RandomDetector)

    def test_pick_component(self):
        config = DrainConfig()
        comp = selc.selectComponent(
            name="Drain", config=config, component_type="parsers"
        )

        assert isinstance(comp, DrainParser)

    def test_pick_component_no_name(self):
        config = DrainConfig()
        comp = selc.selectComponent(config=config, component_type="parsers")

        assert isinstance(comp, DrainParser)

    def test_pick_multiple_components(self):
        configs = [
            {
                "detectors": {
                    "RandomDetector": {"method_type": "random_detector"}
                }
            },
            RandomDetectorConfig(),
        ]
        names = ["RandomDetector", "RandomDetector"]

        for component in selc.selectComponents(
            configs=configs, names=names, component_type="detectors"
        ):
            assert isinstance(component, RandomDetector)

    def test_pick_multiple_components_no_names(self):
        configs = [
            {
                "detectors": {
                    "RandomDetector": {"method_type": "random_detector"}
                }
            },
            RandomDetectorConfig(),
        ]
        for component in selc.selectComponents(
            configs=configs, component_type="detectors"
        ):
            assert isinstance(component, RandomDetector)
