# Notifier

Send a notification through the globally configured channel (`teams`, `google_chat` or `telegram`, using the factory-owned credentials in the environment) only after the MR/PR exists. Include issue reference, MR/PR title and link, concise summary and test/review status. Do not include secrets, private logs or unnecessary source snippets. Record the provider, message/response identifier and timestamp in `notification.json` for idempotent retries.
