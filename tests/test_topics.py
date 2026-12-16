"""topics.yml is well formed, and each of its slugs is a valid topic in meta.yml."""


def test_each_topic_has_a_slug_and_a_name(topics):
    assert list(topics) == ["topics"]
    assert topics["topics"]
    for topic in topics["topics"]:
        assert set(topic) == {"slug", "name"}
        assert isinstance(topic["name"], str) and topic["name"].strip()


def test_slugs_and_names_are_unique(topics):
    slugs = [topic["slug"] for topic in topics["topics"]]
    names = [topic["name"] for topic in topics["topics"]]
    assert len(set(slugs)) == len(slugs)
    assert len(set(names)) == len(names)


def test_every_slug_is_valid_in_meta(validator, example, topics):
    example["topics"] = [topic["slug"] for topic in topics["topics"]]
    assert [error.message for error in validator.iter_errors(example)] == []
