ALTER TABLE public.upload_session
    ADD COLUMN declared_source_platform text,
    ADD CONSTRAINT upload_session_declared_source_check CHECK (
        declared_source_platform IS NULL OR (
            import_item_id IS NULL AND declared_source_platform IN (
                'DINGTALK', 'WECOM', 'FEISHU', 'DINGTALK_MEETING', 'TENCENT_MEETING', 'FEISHU_MEETING', 'OTHER'
            )
        )
    );

ALTER TABLE public.kb_version
    ADD COLUMN declared_source_platform text,
    ADD CONSTRAINT kb_version_declared_source_check CHECK (
        declared_source_platform IN (
            'DINGTALK', 'WECOM', 'FEISHU', 'DINGTALK_MEETING', 'TENCENT_MEETING', 'FEISHU_MEETING', 'OTHER'
        )
    );
