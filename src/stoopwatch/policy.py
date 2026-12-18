"""Repository selection shared by source collection and access rechecks."""


def enabled_repositories(policy, preferences) -> set[int]:
    configured = {item.repository_id for item in policy.repositories}
    linked = {item["repository_id"] for item in preferences.get("repositories", [])}
    return configured | linked if policy.use_linked_repositories else configured
