# /autobot — Multi-bot title search

## Admin workflow
1. Run `/autobot` in the main bot's private chat.
2. Select **Add Bot**, then send a BotFather token. The token is checked against Telegram before it is saved and the bot starts.
3. Use `/autobot` to refresh the running list or remove a bot. Removed clients are stopped and their database records are deleted.
4. Active bot credentials are persisted in MongoDB and restored during application startup.

## Group behavior
- Each added bot registers its own group-message and callback handlers and has its own client instance and selection map.
- It responds only in groups where Telegram confirms that the added bot is an administrator.
- It searches only `catalog_pages.title` and returns matching title buttons. It does not inspect descriptions, episode groups, filenames, or media metadata.
- If there are no title matches, it sends no message.
- Selecting a title calls the existing `broadcast_autoupdate` pipeline with the selected catalog page and the configured Auto-Update channels. No confirmation step is used.

## Operational notes
- The main bot must have the admin ID configured correctly.
- Each added bot must be promoted to administrator in the groups it should monitor.
- The Auto-Update channels must already be configured and the primary bot must retain its existing channel-post permissions.
- Bot tokens are stored in the application's MongoDB database. Restrict database access and backups accordingly.
- Telegram imposes practical API and connection limits; "unlimited" means no application-level bot-count cap, not an unlimited Telegram quota.
- This environment supports syntax compilation. Live Telegram token validation, group permissions, and channel posting require deployment credentials and were not testable offline.
