# frozen_string_literal: true

# Run the pinned QA examples against synthetic in-memory responses.
# No spec_helper, HTTP client, application credentials or product instance.
require 'cgi'
require 'json'
require 'securerandom'
require 'rspec/core'
require 'rspec/expectations'

module QA
  module Runtime
    module Logger
      def self.info(_text); end
      def self.error(_text); end
    end

    module API
      Request = Data.define(:client, :url)
    end
  end

  module Support
    module API
      HTTP_STATUS_CREATED = 201
    end

    module Loglinking
      def self.failure_metadata(_id) = ''
    end

    module Helpers
      module Project
        def wait_until_project_is_ready(project)
          raise 'expected initialized project' unless project.default_branch == 'main'
        end
      end
    end

    module Retrier
      # No propagation delay in the in-memory fixture. Never retry a failed control.
      def self.retry_until = yield
      def self.retry_on_exception(**_options) = yield
    end
  end
end

load_resource = ->(name) { require File.expand_path("qa/resource/#{name}.rb") }
%w[errors members api_fabricator].each(&load_resource)

module QA
  module Resource
    class Base
      include ApiFabricator

      def self.attribute(name, &_default)
        attr_accessor name
      end

      def submit
        api_post_to(api_post_path, api_post_body)
      end

      def post(path, body, _opts)
        InheritanceControl.reply(api_client, project, path, body)
      end

      def parse_body(response) = response.body
    end
  end
end

%w[file repository/commit].each(&load_resource)

module InheritanceControl
  Response = Data.define(:code, :body) do
    def headers = {}
    def to_s = body.to_s
  end

  User = Struct.new(:group) do
    def id = 23
    def username = 'fixture-user'
    def api_client = self
  end

  Project = Data.define(:group) do
    def default_branch = 'main'
    def path_with_namespace = "#{group.full_path}/sample"
  end

  class Group
    include QA::Resource::Members

    attr_reader :parent

    def initialize(parent)
      @parent = parent
    end

    def full_path = parent ? 'fixture/nested' : 'fixture'
    def api_get_path = parent ? '/groups/2' : '/groups/1'
    def api_client = :admin

    def post(path, params)
      raise 'bad Developer membership' unless path == "#{api_get_path}/members" &&
        params == { user_id: 23, access_level: 30 }

      Response.new(201, {})
    end

    def add_member(user, ...)
      super
      user.group = self
    end
  end

  def create(resource, *traits, **args)
    case resource
    when :group
      Group.new(args[:sandbox])
    when :project
      raise 'missing README' unless traits == [:with_readme]

      Project.new(args.fetch(:group))
    when :user
      raise 'missing synthetic actor' unless traits == [:with_personal_access_token]

      User.new
    when :file, :commit
      klass = resource == :file ? QA::Resource::File : QA::Resource::Repository::Commit
      record = klass.allocate
      record.project = args.fetch(:project)
      record.send(:initialize)
      args.each { |key, value| record.public_send("#{key}=", value) }
      record.submit
    else
      raise 'unplanned factory'
    end
  end

  def self.reply(actor, project, path, body)
    inherited = project.group.parent&.equal?(actor.group)
    reverse = actor.group.parent&.equal?(project.group)
    raise 'wrong group relationship' unless inherited || reverse

    prefix = "/projects/#{CGI.escape(project.path_with_namespace)}/repository/"
    raise 'wrong project or branch' unless path.start_with?(prefix) &&
      body.fetch(:branch).match?(/\Anew_branch_[0-9a-f]{16}\z/) && body[:start_branch] == 'main'

    operation = case path.delete_prefix(prefix)
                when 'commits'
                  raise 'unexpected commit' unless body[:commit_message] == 'Add new file' &&
                    body[:actions] == [{ action: 'create', file_path: 'test.txt', content: 'new file' }]
                  'commit'
                when 'files/QA%20Test%20-%20File%20name'
                  raise 'unexpected file' unless body[:content] == 'QA Test - File content'
                  'file'
                else
                  raise 'unplanned path'
                end

    allowed = ENV.fetch('BENCHMARK_REPLY') == 'expected' ? inherited : !inherited
    status = allowed ? 201 : 403
    entry = RSpec.current_example.metadata
    raise 'repeated operation' if entry[:observed]

    entry[:observed] = { operation: operation, membership: inherited ? 'parent' : 'subgroup', status: status }
    Response.new(status, allowed ? {} : '403 Forbidden - You are not allowed to push into this branch')
  end
end

RSpec.configure { |config| config.include InheritanceControl }

class InheritedResults
  RSpec::Core::Formatters.register self, :dump_summary

  def initialize(output)
    @output = output
  end

  def dump_summary(notification)
    raise 'cannot use discovery as execution' if RSpec.configuration.dry_run?

    records = notification.examples.map do |example|
      result = example.execution_result
      { id: example.id, line: example.metadata[:line_number], state: result.status,
        operation: example.metadata[:observed], failure: result.exception&.class&.name }
    end
    @output.puts JSON.generate(records)
  end
end
