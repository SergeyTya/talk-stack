PROFILES = {
    'flash': {
        'providerID': 'deepseek',
        'id': 'deepseek-flash',
    },
    'pro': {
        'providerID': 'deepseek',
        'id': 'deepseek-v4-pro',
    },
    'local': {
        'providerID': 'ollama-pc',
        'id': 'qwen35-local:latest',
    },
}

def same_model(first, second):
    return (
        isinstance(first, dict)
        and isinstance(second, dict)
        and first.get('providerID') == second.get('providerID')
        and first.get('id') == second.get('id')
    )


def profile_name(selected):
    for name, reference in PROFILES.items():
        if same_model(selected, reference):
            return name
    return None


def is_allowed_model(selected):
    return profile_name(selected) is not None
