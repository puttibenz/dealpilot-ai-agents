"""
Tests for Research Agent & Live/Fallback Web Search Tools
"""

from unittest.mock import MagicMock, patch

from models.data_models import CompanyResearch
from tools.search_tools import (
    extract_pain_points,
    generate_talking_points,
    research_company_profile,
    search_company_news,
    search_company_news_with_sources,
)


def test_search_company_news_mock_mode():
    """Test deterministic mock fallback for known B2B companies and unknown companies."""
    stripe_news = search_company_news("Stripe", search_mode="mock")
    assert len(stripe_news) == 3
    assert any("stripe" in news.lower() for news in stripe_news)

    unknown_news = search_company_news("Unknown Inc", search_mode="mock")
    assert len(unknown_news) == 3
    assert any("Unknown Inc" in news for news in unknown_news)


def test_search_company_news_live_ddgs_path():
    """Test live ddgs search path returns real news and verifiable URLs."""
    fake_ddgs_instance = MagicMock()
    fake_ddgs_instance.news.return_value = [
        {
            "title": "Stripe launches global billing automation",
            "source": "TechCrunch",
            "url": "https://techcrunch.com/stripe-billing",
        }
    ]
    with patch("ddgs.DDGS", return_value=fake_ddgs_instance):
        res = search_company_news_with_sources("Stripe", search_mode="live")
        assert res["search_mode"] == "ddgs"
        assert res["recent_news"] == ["Stripe launches global billing automation"]
        assert "https://techcrunch.com/stripe-billing" in res["sources"][0]


def test_extract_pain_points():
    """Test pain point extraction for both mock DB news and dynamic news."""
    stripe_news = [
        "Stripe expands global billing and stablecoin settlement capabilities for enterprise platforms"
    ]
    pain_points = extract_pain_points(stripe_news)
    assert len(pain_points) > 0
    assert any("revenue" in p.lower() or "transaction" in p.lower() for p in pain_points)

    dynamic_news = ["SomeCorp Inc announces major expansion of workflow automation"]
    dynamic_pain = extract_pain_points(dynamic_news)
    assert len(dynamic_pain) > 0
    assert any("scaling" in p.lower() or "manual" in p.lower() for p in dynamic_pain)


def test_generate_talking_points_and_profile():
    """Test talking point generation and integrated company research profile."""
    research = CompanyResearch(
        company="Snowflake",
        recent_news=["Snowflake accelerates enterprise AI data cloud deployments"],
        pain_points=["Manual pipeline monitoring slows response times."],
        sources=["TechCrunch"],
    )
    talking_points = generate_talking_points(research)
    assert len(talking_points) == 3
    assert any("snowflake" in pt.lower() for pt in talking_points)

    profile = research_company_profile("Datadog", search_mode="mock")
    assert profile["company"] == "Datadog"
    assert profile["search_mode"] == "mock"
    assert len(profile["recent_news"]) == 3
    assert len(profile["sources"]) >= 1
