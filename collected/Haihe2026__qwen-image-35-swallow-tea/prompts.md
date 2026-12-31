# Swallow Tea · Qwen-Image-3.5

These are experiments for a separate image editor. The local scene is drawn in code. Keep the original PNG and inspect one edit at a time. See [Alibaba Cloud's release notes](https://help.aliyun.com/zh/model-studio/newly-released-models.md) and check your own access and costs before trying a provider.

## 1 · Paint only the belly

Use **before.png** as the base image. Outline the blank front of the pot below the blue collar and above the foot. Leave the spout, handle and cup outside the selection.

> Paint two dark cobalt swallows flying toward one another on the porcelain. The left bird is a little higher and larger. Give each a forked tail and a small vermilion throat. A flowering plum branch enters low on the left, with the thinnest twigs disappearing around the curve. Preserve the soft white window reflection over the pigment. Leave the lid, blue bands and the bird on the cup untouched.

## 2 · Test the cutout

Use the result of the first edit, or **after.png**, as the single input. Request RGBA output where available.

> Return just this teapot with its lid, original proportions and painted details. Keep the full frame and all object coordinates. Give me a transparent background, including the open space inside the handle. Remove the saucer, tea, petals and cast shadow. Keep the spout opening opaque and dark.

Try the same under two solid background colors. A white patch in the handle or a checker pattern inside the exported pixels indicates an unsuccessful cutout. The offline **Isolate pot** button generates a reference silhouette without a model.

## 中文实验

1. 用 before.png 作底图，只圈出壶颈蓝线下方、足圈上方的壶腹。画两只相向的青花燕子，左高右低，尾羽分叉，喉部一点朱红。梅枝从左下伸入，细枝随弧面收窄。让原有窗光覆盖彩绘，保留壶盖、颈圈、壶嘴、把手和杯上原来的燕子。
2. 用改好的图片或 after.png，选择可用的 RGBA 输出。单独保留瓷壶与盖子，保持原画布和物体位置。清除茶杯、托盘、花瓣和投影。把手内部也要透明，壶嘴开口仍需保留深色。
3. 在黑白两种底色上检查边缘。观察壶嘴是否变形，镂空处有没有白块。可用离线场景的 Isolate pot 导出手绘对照。

以上提示词尚未调用云端验证。

