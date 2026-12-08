-- Run in CHEMTRNDB as a database owner. No changes are made to the tag master.
SET XACT_ABORT ON;
GO
IF DATABASE_PRINCIPAL_ID('pi_tag_submitter') IS NULL
    CREATE ROLE [pi_tag_submitter];
IF DATABASE_PRINCIPAL_ID('pi_tag_admin') IS NULL
    CREATE ROLE [pi_tag_admin];
GO
IF OBJECT_ID('datafactory.PI_TagChoice', 'U') IS NULL
BEGIN
    CREATE TABLE datafactory.PI_TagChoice (
        choice_type varchar(20) NOT NULL,
        choice_value nvarchar(255) NOT NULL,
        is_active bit NOT NULL CONSTRAINT DF_PI_TagChoice_active DEFAULT 1,
        updated_by nvarchar(256) NOT NULL,
        updated_at datetime2(7) NOT NULL CONSTRAINT DF_PI_TagChoice_updated DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_PI_TagChoice PRIMARY KEY (choice_type, choice_value),
        CONSTRAINT CK_PI_TagChoice_type CHECK (choice_type IN ('pipeline', 'pi_server', 'calc_basis'))
    );
    INSERT datafactory.PI_TagChoice (choice_type, choice_value, updated_by)
    SELECT 'pipeline', pipeline_id, ORIGINAL_LOGIN()
    FROM datafactory.CHEMBI_MST_pi_tag_master WHERE pipeline_id IS NOT NULL
    GROUP BY pipeline_id
    UNION ALL
    SELECT 'pi_server', pi_server, ORIGINAL_LOGIN()
    FROM datafactory.CHEMBI_MST_pi_tag_master WHERE pi_server IS NOT NULL
    GROUP BY pi_server
    UNION ALL
    SELECT 'calc_basis', calc_basis, ORIGINAL_LOGIN()
    FROM datafactory.CHEMBI_MST_pi_tag_master WHERE calc_basis IS NOT NULL
    GROUP BY calc_basis;
END;
GO
IF OBJECT_ID('datafactory.PI_TagRequest', 'U') IS NULL
BEGIN
    CREATE TABLE datafactory.PI_TagRequest (
        request_id uniqueidentifier NOT NULL CONSTRAINT DF_PI_TagRequest_id DEFAULT NEWID(),
        batch_id uniqueidentifier NOT NULL,
        pipeline_id nvarchar(255) NOT NULL,
        tag_name nvarchar(512) NOT NULL,
        pi_server nvarchar(255) NOT NULL,
        calc_basis nvarchar(255) NULL,
        unit nvarchar(255) NULL,
        description nvarchar(max) NULL,
        remarks nvarchar(max) NULL,
        status varchar(16) NOT NULL CONSTRAINT DF_PI_TagRequest_status DEFAULT 'Pending',
        submitted_by nvarchar(256) NOT NULL,
        submitted_at datetime2(7) NOT NULL CONSTRAINT DF_PI_TagRequest_submitted DEFAULT SYSUTCDATETIME(),
        reviewed_by nvarchar(256) NULL,
        reviewed_at datetime2(7) NULL,
        review_reason nvarchar(1000) NULL,
        CONSTRAINT PK_PI_TagRequest PRIMARY KEY (request_id),
        CONSTRAINT CK_PI_TagRequest_status CHECK (status IN ('Pending', 'Approved', 'Rejected')),
        CONSTRAINT CK_PI_TagRequest_review CHECK (
            (status = 'Pending' AND reviewed_by IS NULL AND reviewed_at IS NULL)
            OR (status IN ('Approved', 'Rejected') AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)
        ),
        CONSTRAINT CK_PI_TagRequest_reason CHECK (
            status <> 'Rejected' OR NULLIF(LTRIM(RTRIM(review_reason)), '') IS NOT NULL
        )
    );
    CREATE INDEX IX_PI_TagRequest_pending ON datafactory.PI_TagRequest
        (pipeline_id, pi_server, status) INCLUDE (tag_name);
    CREATE INDEX IX_PI_TagRequest_owner ON datafactory.PI_TagRequest
        (submitted_by, submitted_at DESC);
END;
GO
CREATE OR ALTER PROCEDURE datafactory.pi_tag_choices
    @include_inactive bit = 0
AS
BEGIN
    SET NOCOUNT ON;
    IF @include_inactive = 1 AND ISNULL(IS_ROLEMEMBER('pi_tag_admin'), 0) <> 1
        THROW 50001, 'PI_REGISTRY: Administrator database role is required.', 1;
    SELECT choice_type, choice_value, is_active, updated_by, updated_at
    FROM datafactory.PI_TagChoice
    WHERE is_active = 1 OR @include_inactive = 1
    ORDER BY choice_type, choice_value;
END;
GO
CREATE OR ALTER PROCEDURE datafactory.pi_tag_save_choice
    @choice_type varchar(20), @choice_value nvarchar(max), @is_active bit
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF ISNULL(IS_ROLEMEMBER('pi_tag_admin'), 0) <> 1
        THROW 50001, 'PI_REGISTRY: Administrator database role is required.', 1;
    SET @choice_value = LTRIM(RTRIM(@choice_value));
    IF @choice_type IS NULL OR @choice_type NOT IN ('pipeline', 'pi_server', 'calc_basis')
       OR NULLIF(@choice_value, '') IS NULL OR DATALENGTH(@choice_value) > 510 OR @is_active IS NULL
        THROW 50001, 'PI_REGISTRY: Choose a valid type and a value of 1-255 characters.', 1;
    BEGIN TRY
        BEGIN TRANSACTION;
        UPDATE datafactory.PI_TagChoice WITH (UPDLOCK, HOLDLOCK)
        SET is_active = @is_active, updated_by = ORIGINAL_LOGIN(), updated_at = SYSUTCDATETIME()
        WHERE choice_type = @choice_type AND choice_value = @choice_value;
        IF @@ROWCOUNT = 0
            INSERT datafactory.PI_TagChoice (choice_type, choice_value, is_active, updated_by)
            VALUES (@choice_type, @choice_value, @is_active, ORIGINAL_LOGIN());
        COMMIT TRANSACTION;
        SELECT @choice_type AS choice_type;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
        THROW;
    END CATCH;
END;
GO
CREATE OR ALTER PROCEDURE datafactory.pi_tag_submit
    @pipeline nvarchar(max), @pi_server nvarchar(max), @calc_basis nvarchar(max), @rows nvarchar(max)
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    SET @pipeline = LTRIM(RTRIM(@pipeline));
    SET @pi_server = LTRIM(RTRIM(@pi_server));
    SET @calc_basis = CASE WHEN @pipeline = 'COMP_EVENT' THEN NULL ELSE LTRIM(RTRIM(@calc_basis)) END;
    IF ISNULL(ISJSON(@rows), 0) <> 1 OR LEFT(LTRIM(@rows), 1) <> '['
        THROW 50001, 'PI_REGISTRY: Supply a JSON array of tag rows.', 1;
    IF EXISTS (SELECT 1 FROM OPENJSON(@rows) WHERE type <> 5)
        THROW 50001, 'PI_REGISTRY: Every tag row must be an object.', 1;
    DECLARE @tags TABLE (tag_name nvarchar(max), unit nvarchar(max), description nvarchar(max), remarks nvarchar(max));
    INSERT @tags
    SELECT LTRIM(RTRIM(tag_name)), unit, description, remarks
    FROM OPENJSON(@rows) WITH (
        tag_name nvarchar(max), unit nvarchar(max), description nvarchar(max), remarks nvarchar(max)
    );
    IF (SELECT COUNT(*) FROM @tags) NOT BETWEEN 1 AND 500
       OR EXISTS (
           SELECT 1 FROM @tags WHERE NULLIF(tag_name, '') IS NULL OR DATALENGTH(tag_name) > 1024
           OR DATALENGTH(unit) > 510 OR tag_name LIKE '%''%' OR tag_name LIKE '%"%'
           OR CHARINDEX(';', tag_name) > 0 OR CHARINDEX(',', tag_name) > 0
       )
        THROW 50001, 'PI_REGISTRY: Invalid or empty tag names, field lengths or batch size.', 1;
    IF EXISTS (SELECT tag_name FROM @tags GROUP BY tag_name HAVING COUNT(*) > 1)
        THROW 50001, 'PI_REGISTRY: Duplicate tag names within the batch.', 1;
    DECLARE @batch uniqueidentifier = NEWID();
    BEGIN TRY
        BEGIN TRANSACTION;
        IF NOT EXISTS (SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
                       WHERE choice_type = 'pipeline' AND choice_value = @pipeline AND is_active = 1)
           OR NOT EXISTS (SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
                          WHERE choice_type = 'pi_server' AND choice_value = @pi_server AND is_active = 1)
           OR (@pipeline <> 'COMP_EVENT' AND NOT EXISTS (
               SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
               WHERE choice_type = 'calc_basis' AND choice_value = @calc_basis AND is_active = 1
           ))
            THROW 50001, 'PI_REGISTRY: Select active choices supplied by an administrator. Refresh the choices.', 1;
        IF EXISTS (
            SELECT 1 FROM datafactory.CHEMBI_MST_pi_tag_master AS m WITH (UPDLOCK, HOLDLOCK)
            JOIN @tags AS t ON t.tag_name = m.tag_name
            WHERE m.pipeline_id = @pipeline AND m.pi_server = @pi_server
        )
            THROW 50001, 'PI_REGISTRY: A tag in this batch already exists in the master.', 1;
        IF EXISTS (
            SELECT 1 FROM datafactory.PI_TagRequest AS r WITH (UPDLOCK, HOLDLOCK)
            JOIN @tags AS t ON t.tag_name = r.tag_name
            WHERE r.pipeline_id = @pipeline AND r.pi_server = @pi_server AND r.status = 'Pending'
        )
            THROW 50001, 'PI_REGISTRY: A tag in this batch already has a pending request.', 1;
        INSERT datafactory.PI_TagRequest
            (batch_id, pipeline_id, tag_name, pi_server, calc_basis, unit, description, remarks, submitted_by)
        SELECT @batch, @pipeline, tag_name, @pi_server, @calc_basis, unit, description, remarks, ORIGINAL_LOGIN()
        FROM @tags;
        COMMIT TRANSACTION;
        SELECT CONVERT(varchar(36), @batch) AS batch_id, (SELECT COUNT(*) FROM @tags) AS submitted;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
        THROW;
    END CATCH;
END;
GO
CREATE OR ALTER PROCEDURE datafactory.pi_tag_requests
    @admin bit = 0, @status varchar(16) = NULL, @offset int = 0, @page_size int = 25
AS
BEGIN
    SET NOCOUNT ON;
    IF @admin IS NULL OR (@admin = 1 AND ISNULL(IS_ROLEMEMBER('pi_tag_admin'), 0) <> 1)
        THROW 50001, 'PI_REGISTRY: Administrator database role is required.', 1;
    IF (@status IS NOT NULL AND @status NOT IN ('Pending', 'Approved', 'Rejected'))
       OR @offset < 0 OR @page_size NOT BETWEEN 1 AND 100
        THROW 50001, 'PI_REGISTRY: Invalid request filter or page.', 1;
    SELECT * INTO #visible FROM datafactory.PI_TagRequest
    WHERE (@admin = 1 OR submitted_by = ORIGINAL_LOGIN()) AND (@status IS NULL OR status = @status);
    SELECT totals.total_count, page.*
    FROM (SELECT COUNT_BIG(*) AS total_count FROM #visible) AS totals
    OUTER APPLY (
        SELECT * FROM #visible ORDER BY submitted_at DESC, request_id
        OFFSET @offset ROWS FETCH NEXT @page_size ROWS ONLY
    ) AS page
    ORDER BY page.submitted_at DESC, page.request_id;
END;
GO
CREATE OR ALTER PROCEDURE datafactory.pi_tag_review
    @request_id uniqueidentifier, @decision varchar(16), @reason nvarchar(max) = NULL
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    IF ISNULL(IS_ROLEMEMBER('pi_tag_admin'), 0) <> 1
        THROW 50001, 'PI_REGISTRY: Administrator database role is required.', 1;
    IF @decision IS NULL OR @decision NOT IN ('Approved', 'Rejected')
       OR DATALENGTH(@reason) > 2000
       OR (@decision = 'Rejected' AND NULLIF(LTRIM(RTRIM(@reason)), '') IS NULL)
        THROW 50001, 'PI_REGISTRY: Choose a decision and supply a reason when rejecting (maximum 1000 characters).', 1;
    BEGIN TRY
        BEGIN TRANSACTION;
        DECLARE @status varchar(16);
        SELECT @status = status FROM datafactory.PI_TagRequest WITH (UPDLOCK, HOLDLOCK)
        WHERE request_id = @request_id;
        IF @status IS NULL OR @status <> 'Pending'
            THROW 50001, 'PI_REGISTRY: This request is missing or already reviewed. Refresh the queue.', 1;
        IF @decision = 'Approved'
        BEGIN
            IF EXISTS (
                SELECT 1 FROM datafactory.PI_TagRequest AS r
                WHERE r.request_id = @request_id AND (
                    NOT EXISTS (SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
                                WHERE choice_type = 'pipeline' AND choice_value = r.pipeline_id AND is_active = 1)
                    OR NOT EXISTS (SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
                                   WHERE choice_type = 'pi_server' AND choice_value = r.pi_server AND is_active = 1)
                    OR (r.pipeline_id <> 'COMP_EVENT' AND NOT EXISTS (
                        SELECT 1 FROM datafactory.PI_TagChoice WITH (HOLDLOCK)
                        WHERE choice_type = 'calc_basis' AND choice_value = r.calc_basis AND is_active = 1
                    ))
                )
            )
                THROW 50001, 'PI_REGISTRY: A selected choice is now inactive. Reactivate it or reject this request.', 1;
            IF EXISTS (
                SELECT 1 FROM datafactory.CHEMBI_MST_pi_tag_master AS m WITH (UPDLOCK, HOLDLOCK)
                JOIN datafactory.PI_TagRequest AS r
                  ON m.pipeline_id = r.pipeline_id AND m.tag_name = r.tag_name AND m.pi_server = r.pi_server
                WHERE r.request_id = @request_id
            )
                THROW 50001, 'PI_REGISTRY: This tag already exists in the master. Reject the duplicate request.', 1;
            INSERT datafactory.CHEMBI_MST_pi_tag_master
                (pipeline_id, tag_name, pi_server, calc_basis, unit, description,
                 is_active, remarks, updated_at, updated_by)
            SELECT pipeline_id, tag_name, pi_server, calc_basis, unit, description,
                   1, remarks, SYSUTCDATETIME(), ORIGINAL_LOGIN()
            FROM datafactory.PI_TagRequest WHERE request_id = @request_id;
        END;
        UPDATE datafactory.PI_TagRequest
        SET status = @decision, reviewed_by = ORIGINAL_LOGIN(), reviewed_at = SYSUTCDATETIME(), review_reason = @reason
        WHERE request_id = @request_id;
        COMMIT TRANSACTION;
        SELECT CONVERT(varchar(36), @request_id) AS request_id, @decision AS status;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
        THROW;
    END CATCH;
END;
GO
GRANT SELECT ON OBJECT::datafactory.CHEMBI_MST_pi_tag_master TO pi_tag_submitter;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_choices TO pi_tag_submitter;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_submit TO pi_tag_submitter;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_requests TO pi_tag_submitter;
GRANT SELECT ON OBJECT::datafactory.CHEMBI_MST_pi_tag_master TO pi_tag_admin;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_choices TO pi_tag_admin;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_submit TO pi_tag_admin;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_requests TO pi_tag_admin;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_save_choice TO pi_tag_admin;
GRANT EXECUTE ON OBJECT::datafactory.pi_tag_review TO pi_tag_admin;
DENY SELECT, INSERT, UPDATE, DELETE ON OBJECT::datafactory.PI_TagChoice TO pi_tag_submitter, pi_tag_admin;
DENY SELECT, INSERT, UPDATE, DELETE ON OBJECT::datafactory.PI_TagRequest TO pi_tag_submitter, pi_tag_admin;
DENY INSERT, UPDATE, DELETE ON OBJECT::datafactory.CHEMBI_MST_pi_tag_master TO pi_tag_submitter, pi_tag_admin;
-- Same-owner stored procedures use ownership chaining for the approved operations.
-- Assign Entra groups to these database roles separately; see README.md.
GO
