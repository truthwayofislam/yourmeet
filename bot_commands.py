from telegram import BotCommand


MAIN_BOT_COMMANDS = (
    BotCommand("start", "Create or update profile"),
    BotCommand("cancel", "Cancel profile setup"),
    BotCommand("browse", "Browse and swipe profiles"),
    BotCommand("matches", "See your matches"),
    BotCommand("profile", "View your profile"),
    BotCommand("stats", "View your activity stats"),
    BotCommand("premium", "View Premium plans"),
    BotCommand("likes", "See your likes"),
    BotCommand("mystery", "Manage Mystery Mode"),
    BotCommand("share", "Invite friends"),
    BotCommand("language", "Change your language"),
    BotCommand("boost", "Boost your profile"),
    BotCommand("block", "Block a user"),
    BotCommand("filters", "Set age and distance filters"),
    BotCommand("engagement", "Manage optional AI prompts"),
    BotCommand("letter", "Send an anonymous letter"),
    BotCommand("letters", "Manage random-letter settings"),
    BotCommand("editprofile", "Edit your profile"),
    BotCommand("delete", "Delete your account"),
    BotCommand("confirmdelete", "Confirm account deletion"),
    BotCommand("about", "About Vibely"),
    BotCommand("help", "Show all commands"),
)
