提供 reviewKeys 的档案只需要重新判断列出的条目。insights 只返回这些条目；没有充分证据的条目省略。已有判断作为上下文使用。引用证据时使用当前 evidenceCatalog 中的编号。

标签 category 和 role 对应 business，purpose 对应 usage，skill 对应 skill。对应判断不在 reviewKeys 内时，标签字段填 null。若 refreshOverview 为 true，根据保留的判断和本次的新判断生成 headline 和 change。任务量、下载率和余额等精确数值由事实和证据字段展示，正文概述变化的方向与使用情况。

observedImages 是已经核验和记录的图片观察。observations 只为本次 images 中实际附带的输入、输出图片组提供，每个 row_key 恰好一条。简述原图可见的输入特征、输出变化和保留内容，区分实际观察和任务目标，保留不同图片之间可比较的细节。对照明确提供的批注，批注里的推断仍须由图片或其他证据支持。没有附图时返回空列表。
