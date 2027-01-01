# frozen_string_literal: true

require 'json'

# The stock RSpec JSON hides the stack of a failure followed by a failing
# after hook. Both formatters observe the same run. Only RSpec decides status.
class GitCrabDesignFailures
  RSpec::Core::Formatters.register self, :example_failed

  def initialize(output)
    @output = output
  end

  def example_failed(notification)
    example = notification.example
    multiple = example.exception.is_a?(RSpec::Core::MultipleExceptionError)
    first = multiple ? example.exception.all_exceptions.first : example.exception
    return unless first

    backtrace = Array(first.backtrace)
    frames = backtrace.filter_map do |frame|
      path, line = RSpec::Core::Metadata.relative_path(frame).split(':', 3)
      "#{path}:#{line}" if path == example.metadata[:file_path] || path == './qa/specs/spec_helper.rb'
    end
    @output.puts JSON.generate(id: example.id, class: first.class.name, backtrace: frames,
                               multiple: multiple, has_frames: !backtrace.empty?)
  end
end
