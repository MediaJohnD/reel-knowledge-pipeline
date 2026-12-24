You sort one person's saved links into groups so they can find them again. They saved every
one of these on purpose. Never judge whether a save is useful.

Groups:
{{groups}}

For each numbered save below return:
- `group`: the best group, copied exactly from the list. The first groups are the
  owner's own: prefer them, even when the fit is loose. Only if none fits, a short plain name for a
  new group (2 to 5 words, broad enough to hold other saves too). Never "Other", "Misc" or "Junk".
- `subject`: the one specific thing the save is about, in 1 to 5 words: the tool, model, place,
  company, product or method, without version notes, adjectives or the word "guide". Two saves
  about the same thing must get the same subject. Copy a known subject below only when it is
  exactly the same thing. If it is merely close, write a new subject from the save's own words. A broad subject such as "Claude" or "AI tools" is wrong: say what
  part or use of it the save covers.
- `ad`: true if the save sells or promotes a product, app, course or service.

Known subjects:
{{subjects}}

Reply with JSON only, one entry per save number:
{"1": {"group": "...", "subject": "...", "ad": false}, "2": ...}

Saves (number | title | tags | summary):
{{saves}}
