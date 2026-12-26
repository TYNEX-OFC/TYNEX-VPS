# TYNEX VPS — Railway সেটআপ

1. এই ফোল্ডারের ফাইলগুলো একটি **private** GitHub repo-তে আপলোড করুন।
2. Railway → New Project → Deploy from GitHub repo।
3. Service → Variables:
   - `BOT_TOKEN` = @BotFather থেকে নেওয়া টোকেন
   - `OWNER_CHAT_ID` = আপনার টেলিগ্রাম ID
4. Service-এ একটি Volume যোগ করুন (mount path: `/data`)। না করলে রিডিপ্লয়ে প্রজেক্ট মুছে যাবে।
5. Deploy করে টেলিগ্রামে /start দিন। Replica ১টিই রাখুন।

## Self-ping
Service → Settings → Networking → Generate Domain (port 8080)। তারপর redeploy দিলে self-ping চালু হবে।
