from tools import agent_cards


def test_every_agent_card_matches_the_live_qca_export():
    """agents/*.md must show the prompt, model, tools and skills that QCA runs, not an old copy."""
    assert agent_cards.main(["--check"]) == 0
