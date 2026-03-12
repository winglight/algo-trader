
- ![](https://preview.redd.it/prompting-my-way-into-profitability-with-ai-week-1-czr-v0-acgpu1jlepng1.png?width=640&crop=smart&auto=webp&s=642cf71fa4e8a85a6d9496e047b53d4b6b62f685)!
- ![](https://preview.redd.it/prompting-my-way-into-profitability-with-ai-week-1-czr-v0-uwvwj2jlepng1.png?width=640&crop=smart&auto=webp&s=0690d4ef18ce71eef4cb1ca9a43b8a0159f7d004)!
- ![](https://preview.redd.it/prompting-my-way-into-profitability-with-ai-week-1-czr-v0-iork24mlepng1.png?width=640&crop=smart&auto=webp&s=f24ada754d9b71d897d421819577573b87057b78)!
- ![](https://preview.redd.it/prompting-my-way-into-profitability-with-ai-week-1-czr-v0-25qin1jlepng1.png?width=640&crop=smart&auto=webp&s=25d23f6fde2484d486bbc2cbf56d8a10d1c3e3d0)!

I've been obsessed with using AI for my trading lately. Until now tho I just used it to brainstorm. But lately the models are getting so good at analyzing information, far better than I could ever do, that I'm thinking about just letting them pick the trades for me.

I'm starting a live experiment to see if I can turn $1,000 into $10,000.

For this first run, I'm keeping the prompt at a medium-easy complexity. I gave it enough structure to stay grounded, while leaving plenty of room for the model to do the heavy analytical lifting. My hope is that this will make it easier to figure out later if a losing trade is my fault for giving trash instructions or if the AI is genuinely bad at making decisions. I plan to just tweak the parameters as we go.

**Here is the prompt for this week:**

"Hey Xynth, I need you to find me stocks that have:

﻿﻿1. High abnormal options activity

﻿﻿2. Have had a change of more than 5% over the last month

Then for each of the top candidates, I need you to analyze their Technicals and bring me the top 3 candidates.

Then for each of these candidates, analyze their options chains 1 week out from now and then scout to see if there are any opportunities. Rank these opportunities based on risk/reward and gamma levels / likeliness to hit. For the top opportunity, break down the exact entry, target, and take profit levels."

The ideas behind this prompt are:

1. **Filtering by abnormal options flow and momentum.**
	- This is basically tracking where big money is moving. When an institution places a massive options bet, it sticks out compared to normal daily volume. So the AI is scanning for stocks where someone with way more capital and information than us just made a move.
	- Flow alone can be misleading though. Sometimes those big orders are hedges, not directional bets. That's why the prompt also requires 5%+ price movement over the last month. If big money is flowing in AND the price is already confirming, you got two signals agreeing instead of one.
2. **Technical analysis**
	- Just because a stock has flow and momentum doesn't mean it's a good entry right now. The AI scores each ticker across moving averages, RSI, MACD, trend strength, volume, and Bollinger Bands out of 100. Anything below 70 gets cut.
3. **Gamma levels**
	1. These basically show where market makers are likely to push or pin the price. The AI uses them to set entry, target, and stop so the trade has actual structure.

If you pay attention to the the prompt, you can see it provides a general direction while leaving the exact formulas up to the AI. I intentionally left concepts like "abnormal activity" or "analyze technicals" completely open-ended to see how the model makes judgments. I only got specific at the very end with gamma levels and risk/reward to ensure the final setup was actionable. My market knowledge is fairly limited, so I am sure you guys can easily remix this and come up with way better prompts.