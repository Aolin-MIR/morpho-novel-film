"""Shared continuity guidance for treatment, shot planning and H3 production."""

VERSION = 'shot-local-continuity/v2'
SCREENPLAY_VERSION = 'shot-local-continuity/v2.3'

SCREENPLAY_CONTINUITY = (
    '把全片风格与本镜实物分层。只写当前看得见或听得见的衣色、材质、道具和声源，跨段母题留给剪辑或合成。'
    '先写接过来时谁在哪里、哪一只手或哪个支点承重、道具在哪一侧。变化写成观众可见的触发。'
    '在交接里先碰到、再承重、最后松手，持有者完成合理运动后才能离开画面。后镜从完成的相位继续。'
    '参考分工写清同一人的身份、这场的服装、无演员的地点底图、道具本体和运动轨迹。'
    '沿用从原著和人物表证实的角色身份、关系和称谓。没有依据时用人名和原著称呼，避免按名字、服装或代词猜测。'
    '场面省略或换时空前给一个观众已经认得的动作、地标、光源或可定位声音；不能只靠字幕。'
    '正常物理和有意变形分别写。后者先立基准，写清由谁做何事、变化落在哪个表面、哪几样实物始终一样。'
    '若剧情只改变贴身物件，分别写人物穿戴与位置、可变道具、效果作用区。'
    '优先设计同一干净表演底片加独立物件效果，或拍清人物触发、物件变化和人物反应三步；'
    '遮挡后暴露的皮肤和衣料须来自既定人物与服装参考。'
    '若近似机位接起来会让实物或动作退回，改用连续动作来源，或另给能读到结果的明确新景别；写清该镜进入和离开的可见姿态。'
    '高风险拍点先说清观众必须看到的证据。触物、发力、到位可以是同一个动作，独立的对白、撤手后的另一件事或新机位另给拍点。'
    '同一场尽量复用已经确认的场地、口型和实际动作出点。特写必须能看见关键接点，远景用来交代空间和调度。'
    '越过遮挡后如果结果仍重要，拍出同一主体、同一物件和新的位置；只看见迈步就不写两人都到达。'
    '跨门槛或明暗界线前给固定地标与去向；只有目标侧的落脚、停稳或人物反应能证明完成。'
    '相似道具成组时先交代准确数量、识别特征和初始支点。交接或遮挡结束时仍须看出每件实物在哪里、谁在承重。'
    '当肢体交接和完整说话互相抢时间，让单个说话者完成一句后接反打；拟音、字迹和可精确控制的效果在时间线上执行。'
)

POSITIVE_STAGING = (
    'Keep the photographed space and its established occupants stable. Each object follows its visible path '
    'from the opening placement to the stated finish. Bodies move from their stated points of support. '
    'Continue each motion through its visible result, then settle into the stated ending.'
)

COMPOSITION_SCOPES = {
    'layout': 'framing, blocking and the opening positions only',
    'opening-look': 'the approved opening frame’s framing, positions, surface finish, brushwork and lighting only',
    'body': 'the described subject’s visible body proportions and silhouette only',
    'wardrobe': 'the described garment construction, material and base color only',
}

LOCAL_RENDER_CONTINUITY = (
    '沿用本镜指定的主体、服装底色、剪裁和具体材质。本镜已有的纹样附着原表面，随透视、受光和遮挡变化。'
    '背景、空气和素面按当前实景维持。道具的轮廓、尺度和承重关系贯穿可见动作。'
    '只有已写明的画内触发改变物件状态或在指定表面产生效果。'
)
