# frozen_string_literal: true

require 'cgi'
require 'json'
require 'securerandom'
require 'rspec/core'
require 'rspec/expectations'
require 'stringio'
require_relative 'qa/runtime/address'
require_relative 'qa/runtime/api/request'

# RSpec never receives an endpoint or a credential. The parent owns the receiver.
module QA
  module Runtime
    module User
      module Store
        Client = Data.define(:address, :personal_access_token)
        Actor = Data.define(:username, :api_client)

        def self.test_user
          Actor.new('swap-lab', Client.new('', nil))
        end
      end
    end
  end

  module Support
    module API
      HTTP_STATUS_OK = 200
      Response = Data.define(:code, :body)

      def self.get(url)
        puts JSON.generate(id: RSpec.current_example.id, url: url)
        answer = JSON.parse($stdin.readline)
        Response.new(answer.fetch('status'), answer.fetch('body'))
      end

      def parse_body(response)
        JSON.parse(JSON.generate(response.body), symbolize_names: true)
      end
    end
  end
end

$stdout.sync = true
RSpec.configure do |config|
  config.order = :defined
  config.mock_with :nothing
  config.expect_with :rspec
end
output = StringIO.new
result = RSpec::Core::Runner.run(['--options', '/dev/null', ARGV.fetch(0)], output, output)
rows = RSpec.world.example_groups.flat_map(&:descendants).flat_map(&:examples).map do |example|
  execution = example.execution_result
  state = execution.status.to_s
  if state == 'failed' && !execution.exception.is_a?(RSpec::Expectations::ExpectationNotMetError)
    state = 'error'
  end
  { id: example.id, line: example.metadata.fetch(:line_number), result: state }
end
puts JSON.generate(examples: rows)
exit result
