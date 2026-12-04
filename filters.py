"""Shared, backward-compatible filters for RSS titles and Telegram post text."""

def validate_filters(topic):
    if topic.get('match_mode','any') not in ('any','all'):
        raise ValueError('Режим фильтра должен быть any или all.')
    excluded=topic.get('excluded_keywords',[])
    if not isinstance(excluded,list) or len(excluded)>20 or any(not isinstance(w,str) or not w.strip() or len(w)>200 for w in excluded):
        raise ValueError('Исключения: до 20 непустых слов/фраз, до 200 символов.')


def matches_topic(topic,text):
    validate_filters(topic)
    folded=text.casefold()
    words=topic.get('keywords',[])
    if not words or any(word.casefold() in folded for word in topic.get('excluded_keywords',[])):
        return False
    found=(word.casefold() in folded for word in words)
    return all(found) if topic.get('match_mode','any')=='all' else any(found)
